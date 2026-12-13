"""The sound library: FL's stock sounds, the CC0 packs and user sample folders, searched by how they sound.

Three sources, one listing and one path form (a sound's ``path``, "/"-separated, is
what the loaders and ``fl.read_wav`` take):

- FL's stock content, plain files under its install's ``Data/Patches`` folder:
  ``Plugin presets/<Generators|Effects>/<plugin>/.../<preset>.fst`` and
  ``Packs/.../<sample>.wav`` (also WavPack, FLAC, OGG, MP3, AIFF) and the demo songs' stems
  and loops, ``Misc/Used by demo projects/<song>/<sample>``. Reading that
  folder is the listing, so it is exactly what this FL install has.
- The CC0 sample packs fl-mcp-install downloads (fl/sound_packs.py), under the
  engine's data folder: ``CC0/<pack>/<category>/<sample>.wav``.
- External sample folders the user registers with ``fl-mcp-samples`` (user_sounds.py):
  ``User/<Alias>/<sample>.wav``.

A search ranks by sound: the sound index (sound_index.py) holds each sample's and
each instrument preset's CLAP embedding, and a query is embedded with the same model
(sound_model.py), from words ("punchy dry house kick") or from a reference sound
("sounds like this file"). The caller picks how (``by``):

- "both", the default: a sound whose path holds every word of the query comes first: a
  model that names a sound ("HouseGen CHat 13", "french horn") means that one, and CLAP,
  which ranked such a sample 4th behind a fiddle and an alien SFX preset for "french
  horn", does not know names. Among those, the indexed ones rank by score, then come the
  ones the index does not hold (an effect preset, a file newer than the index), which
  match by name only and have no score: "kick" lists kick samples before the EQ preset
  named "Kick". Then come the rest, by three signals summed into a score: how it sounds
  (the cosine similarity of its audio to the query), its words (up to NAME_WEIGHT for the
  share of the query's words its path holds, "CrunchKick" holding "crunch" and "kick") and
  what its name means (MEANING_WEIGHT times the similarity of the query's text to its
  name's, so "gospel organ" finds "Church organ"). A tempo the query asks for ("drum loop
  120 bpm") ranks the sounds at it (loop_bpm) before the rest, each part in that order.
- "name": the sounds whose path holds the query's words, most of the words first, in
  folder order, indexed or not, with no score. Without the index or the model this is
  how every query is answered.
- "sound": how it sounds alone, the cosine similarity of its audio to the query and/or
  the reference.
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

import numpy as np

from fl_mcp import sound_index, sound_model, user_sounds
from fl_mcp.fl.paths import fl_patches_dir, sound_library_dir, sound_search_dir, user_sounds_dir
from fl_mcp.schemas import LoadKind, SearchBy, Sound

PRESETS_DIR = "Plugin presets"
SAMPLES_DIR = "Packs"
# The stems and loops FL's 20 demo songs use (vocals, adlibs, guitar, bass, drums): the one
# folder outside Packs that holds audio to build with.
DEMO_DIR = "Misc/Used by demo projects"
PACKS_DIR = "CC0"
USER_DIR = user_sounds.USER_DIR
# Plugin presets/<group>/<plugin>/...: what loading a preset of each group does to a channel.
PRESET_GROUPS: dict[str, Literal["instrument", "effect"]] = {"Generators": "instrument", "Effects": "effect"}
PRESET_SUFFIXES = frozenset({".fst"})
SAMPLE_SUFFIXES = frozenset({".wav", ".wv", ".flac", ".ogg", ".mp3", ".aif", ".aiff"})
SEARCH_LIMIT_MAX = 200
# The first folder of a sample's path, and which root it is under.
SAMPLE_TOPS = (SAMPLES_DIR, DEMO_DIR.split("/")[0], PACKS_DIR, USER_DIR)
# A sound whose path holds the query's words gets up to this much on top of its similarity by
# sound: about the spread between a close and a middling candidate. CLAP alone does not know
# "phonk" or "808", and the folders do: on FL 26.1.6.5639, "phonk cowbell" ranked one cowbell in
# its top 5 by sound alone and four with this (2026-11-13). The share and MEANING_WEIGHT, what a
# name's text means, were set together on 242 real queries from arena runs, each one's top 5
# graded from the path by a model: share of relevant results in the top 3 .709 with NAME_WEIGHT
# 0.1 alone, .762 at 0.2, .807 adding meaning at 0.25 (.795 at 0.15) (2026-12-03).
NAME_WEIGHT = 0.2
MEANING_WEIGHT = 0.25
_WORD = re.compile(r"[a-z0-9#]+")
# A tempo a file's name states: "FLS_Scratch hit 120bpm.wav", or a number just before a key as
# producer packs name stems ("Runnin_Away_Vocal_128_Cmaj_Dry.wav").
_BPM = re.compile(r"(\d{2,3}(?:\.\d+)?)\s*bpm|(\d{2,3})[ _-](?-i:[A-G][#b]?(?:maj|min|m))(?![a-z])", re.IGNORECASE)
# A tempo a query asks for: "drum loop 120 bpm", "120bpm".
_QUERY_BPM = re.compile(r"\b(\d{2,3}(?:\.\d+)?)\s*bpm\b", re.IGNORECASE)
# A loop's tempo is read in this octave: a whole number of 4/4 bars has one tempo in it.
LOOP_BPM_LOW = 90.0
# Where a name's words split: "CrunchKick", "OHat", "Kick20".
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")
# Folders that say where a sound is kept, not what it is.
_ROOTS = frozenset({SAMPLES_DIR, *DEMO_DIR.split("/"), PACKS_DIR, USER_DIR, PRESETS_DIR, *PRESET_GROUPS})


@dataclass(frozen=True)
class Library:
    """Where the library's files are on this machine: FL's Data/Patches, the engine's
    sound folder (absent until fl-mcp-install downloads the packs), the sound
    model and index (likewise), and optional user-registered sample folders."""

    stock: Path
    packs: Path
    search: Path
    user: Path | None = None

    def root(self, top: str) -> Path:
        return self.packs if top == PACKS_DIR else self.stock


def library() -> Library:
    return Library(stock=fl_patches_dir(), packs=sound_library_dir(), search=sound_search_dir(), user=user_sounds_dir())


def _combined_index(lib: Library) -> sound_index.SoundIndex | None:
    stock_idx = sound_index.load(lib.search / sound_index.INDEX_FILE)
    user_idx = None if lib.user is None else user_sounds.load_index(lib.user)
    return sound_index.merge(stock_idx, user_idx)


def search_mode(lib: Library) -> str:
    """One line for fl-mcp-doctor: whether fl.sounds ranks by sound on this machine, or
    matches by name only and why (no index or model installed: the download is not
    published, or failed; or onnxruntime has no wheel for this machine)."""
    try:
        index = sound_index.load(lib.search / sound_index.INDEX_FILE)
    except (OSError, ValueError) as exc:
        return f"by name only: the sound index cannot be read ({exc})"
    if index is None:
        return f"by name only: the sound index is not installed in {lib.search}"
    if (problem := sound_model.encoder(lib.search).unavailable()) is not None:
        return f"by name only: {problem}"
    user_idx = None if lib.user is None else user_sounds.load_index(lib.user)
    extra = f" (+ {len(user_idx.paths)} user samples)" if user_idx is not None and user_idx.paths else ""
    return f"by sound: {len(index.paths)} sounds indexed for FL {index.meta.get('fl_build', '(unknown build)')}{extra}"


def is_library_path(path: str) -> bool:
    """Whether ``path`` names a library sound (as fl.sounds lists it), not a file the model wrote."""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    return bool(parts) and parts[0] in (PRESETS_DIR, *SAMPLE_TOPS)


def is_preset_path(path: str) -> bool:
    """Whether ``path`` is under the stock presets folder: loaded as a preset, any other as a sample."""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    return bool(parts) and parts[0] == PRESETS_DIR


def _stock_listing(stock: Path, packs: Path) -> tuple[Sound, ...]:
    """Every stock preset and sample, demo-song sample and pack sample, read once per process, in folder order."""
    files: list[Sound] = []
    for kind, root, folder, suffixes in (
        ("preset", stock, PRESETS_DIR, PRESET_SUFFIXES),
        ("sample", stock, SAMPLES_DIR, SAMPLE_SUFFIXES),
        ("sample", stock, DEMO_DIR, SAMPLE_SUFFIXES),
        ("sample", packs, PACKS_DIR, SAMPLE_SUFFIXES),
    ):
        for directory, subdirs, names in os.walk(root / folder):
            subdirs.sort()
            for file in sorted(names):
                path = Path(directory, file)
                if path.suffix.lower() not in suffixes:
                    continue
                relative = PurePosixPath(path.relative_to(root).as_posix())
                # Plugin presets/<Generators|Effects>/<plugin>/...: the plugin is the third part.
                plugin = relative.parts[2] if kind == "preset" and len(relative.parts) > 3 else None
                files.append(Sound(kind=kind, name=path.stem, plugin=plugin, path=str(relative)))
    return tuple(files)


def _tree_stamp(root: Path) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    try:
        stat = root.stat()
    except OSError:
        digest.update(b"missing")
        return digest.digest()
    digest.update(str(root).encode("utf-8", "surrogatepass"))
    digest.update(stat.st_mtime_ns.to_bytes(8, "little", signed=True))
    digest.update(stat.st_size.to_bytes(8, "little", signed=True))
    if not root.is_dir():
        digest.update(b"not-dir")
        return digest.digest()
    for directory, subdirs, names in os.walk(root):
        subdirs.sort()
        names.sort()
        path = Path(directory)
        try:
            current = path.stat()
        except OSError:
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8", "surrogatepass"))
        digest.update(current.st_mtime_ns.to_bytes(8, "little", signed=True))
        digest.update(current.st_size.to_bytes(8, "little", signed=True))
        for name in names:
            digest.update(name.encode("utf-8", "surrogatepass"))
            digest.update(b"\0")
    return digest.digest()


def _dir_stamp(lib: Library) -> tuple[tuple[str, bytes], ...]:
    roots = [
        lib.stock / PRESETS_DIR,
        lib.stock / SAMPLES_DIR,
        lib.stock / DEMO_DIR,
        lib.packs / PACKS_DIR,
    ]
    if lib.user is not None:
        roots.append(lib.user)
        roots.extend(user_sounds.load_roots(lib.user).values())
    return tuple((str(root), _tree_stamp(root)) for root in roots)


@functools.lru_cache(maxsize=4)
def _listing_cached(lib: Library, _stamp: tuple[tuple[str, bytes], ...]) -> tuple[Sound, ...]:
    base = _stock_listing(lib.stock, lib.packs)
    return base if lib.user is None else base + user_sounds.listing(lib.user)


def listing(lib: Library) -> tuple[Sound, ...]:
    """Every stock preset and sample, demo-song sample, pack sample and registered user sample."""
    return _listing_cached(lib, _dir_stamp(lib))


def search(
    lib: Library,
    query: str = "",
    *,
    like: np.ndarray | None = None,
    kind: LoadKind | None = None,
    plugin: str | None = None,
    limit: int = 20,
    exclude: str | None = None,
    by: SearchBy = "both",
) -> list[Sound]:
    """The library's sounds that best match ``query`` (words describing a sound) and/or
    ``like`` (a reference sound's embedding, reference_embedding), best first, ranked
    ``by`` both name and sound, the name alone or the sound alone (module docstring).

    ``kind`` keeps only presets or samples; ``plugin`` only that plugin's presets
    (exact name, any case); ``exclude`` leaves out one path (the reference itself).
    Without the sound index or model (not installed, or a platform onnxruntime does
    not run on) a "both" query matches by name only and every score is None; ``like``
    and ``by="sound"`` need them and raise ValueError, as ``like`` with ``by="name"`` does.
    """
    asked = _QUERY_BPM.search(query)
    tempo = None if asked is None else float(asked[1])
    words = _WORD.findall((query if asked is None else query[: asked.start()] + query[asked.end() :]).casefold())
    wanted_plugin = plugin.casefold() if plugin is not None else None
    pool = [
        s for s in listing(lib)
        if (kind is None or s.kind == kind)
        and (wanted_plugin is None or (s.plugin or "").casefold() == wanted_plugin)
        and s.path != exclude
    ]
    limit = min(limit, SEARCH_LIMIT_MAX)
    if by == "name" and like is not None:
        raise ValueError("by='name' ranks by the query's words alone; pass like= with by='sound' or by='both'")
    index = _combined_index(lib)
    has_embeddings = index is not None and index.any_embedded
    if like is not None and not has_embeddings:
        raise ValueError("the sound index is not installed here, so nothing can be matched by sound; run fl-mcp-install")
    target = None if like is None else np.asarray(like, dtype=np.float32)
    text = None
    if by != "name" and words and has_embeddings:
        try:
            text = sound_model.encoder(lib.search).text(query)
        except sound_model.ModelMissing:
            text = None
        if text is not None:
            target = text if target is None else target + text
    if not words and tempo is None and target is None:
        return [_described(s, index) for s in pool[:limit]]
    if target is None:
        if by == "sound":
            raise ValueError("the sound model or index is not installed here, so by='sound' cannot rank; run fl-mcp-install, or search by='name'")
        return _by_name(pool, words, tempo, index, limit)
    assert index is not None
    indexed = [s for s in pool if index.has_embedding(s.path)]
    rows = np.fromiter((index.row[s.path] for s in indexed), dtype=np.int64, count=len(indexed))
    scores = index.embeddings[rows] @ target
    if by == "sound":
        return [_described(indexed[i], index, round(float(scores[i]), 3)) for i in np.argsort(-scores, kind="stable")[:limit]]
    share = np.fromiter((_named(words, s.path) if words else 0.0 for s in indexed), dtype=np.float32, count=len(indexed))
    scores += NAME_WEIGHT * share
    if text is not None:
        scores += MEANING_WEIGHT * (index.names[rows] @ text)
    at = np.fromiter((_at(tempo, s.path, index) for s in indexed), dtype=bool, count=len(indexed))
    # At the tempo asked first, then named by every word, then by score; lexsort is stable and sorts by its last key first.
    ranked = [_described(indexed[i], index, round(float(scores[i]), 3)) for i in np.lexsort((-scores, share < 1, ~at))[:limit]]
    named = int(np.count_nonzero(at & (share == 1)))
    # A named sound the index lacks follows the named ones it holds: "kick" means a kick before the EQ preset "Kick".
    unranked = [
        _described(s, index)
        for s in pool
        if words and not index.has_embedding(s.path) and _named(words, s.path) == 1 and _at(tempo, s.path, index)
    ]
    return (ranked[:named] + unranked + ranked[named:])[:limit]


def _by_name(pool: list[Sound], words: list[str], tempo: float | None, index: sound_index.SoundIndex | None, limit: int) -> list[Sound]:
    """The sounds whose path holds some of ``words`` or that play at ``tempo``: those at it first,
    then the most words, in folder order."""
    keyed = [(not _at(tempo, s.path, index), -_named(words, s.path) if words else 0.0, s) for s in pool]
    hits = sorted((key for key in keyed if key[1] < 0 or (tempo is not None and not key[0])), key=lambda key: key[:2])
    return [_described(s, index) for _, _, s in hits[:limit]]


def name_text(path: str) -> str:
    """What a sound's name says, as text to embed: its folders below the library's roots and its
    file name, split where words meet ("Packs/Drums/HiHats/OHat20.wav": "Drums Hi Hats O Hat 20")."""
    parts = [part for part in PurePosixPath(path).with_suffix("").parts if part not in _ROOTS]
    return " ".join(re.findall(r"[A-Za-z0-9#]+", _CAMEL.sub(" ", " ".join(parts))))


def _named(words: list[str], path: str) -> float:
    """The share of ``words`` that begin a word of ``path`` ("kick" names "Kicks/808 Kick.wav"
    and "CrunchKick.wav", "pad" does not name "Drumpad")."""
    line = _words_of(path)
    return sum(f" {w}" in line for w in words) / len(words)


def _at(tempo: float | None, path: str, index: sound_index.SoundIndex | None) -> bool:
    """Whether a sound plays at the ``tempo`` a query asks for (loop_bpm, a loop's length read
    from ``index``); every sound is when it asks for none."""
    if tempo is None:
        return True
    row = None if index is None else index.row.get(path)
    seconds = None if row is None else float(index.measures["seconds"][row])
    bpm = loop_bpm(path, None if seconds is None or np.isnan(seconds) else seconds)
    return bpm is not None and round(bpm) == round(tempo)


@functools.lru_cache(maxsize=1 << 15)
def _words_of(path: str) -> str:
    """A path's words, whole and split where words meet, each after a space, without the file's
    extension: " packs drums kicks crunchkick crunch kick". Cached: a search reads every indexed
    path (10,546), and splitting them anew took 60 to 130 ms a query."""
    stem = str(PurePosixPath(path).with_suffix(""))
    words = _WORD.findall(stem.casefold()) + _WORD.findall(_CAMEL.sub(" ", stem).casefold())
    return "".join(f" {t}" for t in dict.fromkeys(words))


def _described(sound: Sound, index: sound_index.SoundIndex | None, score: float | None = None) -> Sound:
    """``sound`` with its index measurements and its search score."""
    row = None if index is None else index.row.get(sound.path)
    update: dict[str, float | None] = {"score": score} if row is None else {"score": score, **index.measures_of(row)}
    loop = is_loop(sound.path)
    if loop:
        update["pitch"] = None  # a loop's "steady pitch" is whatever its bass note does: not a note to play it at
    if (bpm := loop_bpm(sound.path, update.get("seconds") if loop else None)) is not None:
        update["bpm"] = bpm
    return sound.model_copy(update=update)


def is_loop(path: str) -> bool:
    """Whether a sample is a loop: its folder or its name says so ("Packs/Loops/DL Dubby.wav",
    "FAI_174_DrumLoop_14.wav")."""
    return not is_preset_path(path) and " loop" in _words_of(path)


def loop_bpm(path: str, seconds: float | None) -> float | None:
    """The tempo a sample plays at: the one its name states, else for a loop the one that makes
    its length whole 4/4 bars, folded into LOOP_BPM_LOW..2x (a 4.0 s loop is 120, not 60 or
    240). None when neither says."""
    if (named := _BPM.search(path)) is not None:
        return float(named[1] or named[2])
    if not is_loop(path) or not seconds:
        return None
    bpm = 240 / seconds
    while bpm < LOOP_BPM_LOW:
        bpm *= 2
    while bpm >= 2 * LOOP_BPM_LOW:
        bpm /= 2
    return round(bpm, 1)


def reference_embedding(lib: Library, path: str | None = None, audio: tuple[np.ndarray, int] | None = None) -> np.ndarray:
    """The embedding of a reference sound: a library ``path`` (its index row, or the file
    embedded now) or decoded ``audio`` (frames, sample rate). Raises ValueError when it
    cannot be embedded here."""
    index = _combined_index(lib)
    if index is None or not index.any_embedded:
        raise ValueError("the sound index is not installed here, so nothing can be matched by sound; run fl-mcp-install")
    if path is not None:
        if index.has_embedding(path):
            return index.embeddings[index.row[path]]
        kind: LoadKind = "preset" if path.replace("\\", "/").startswith(PRESETS_DIR + "/") else "sample"
        if kind == "preset":
            raise ValueError(f"{path!r} has no sound in the index; pass a sample or an audio file (an fl.audition render)")
        from fl_mcp.audio import read_wav

        audio = read_wav(resolve(lib, path, "sample"))
    assert audio is not None
    try:
        return sound_model.encoder(lib.search).audio(*audio)
    except sound_model.ModelMissing as exc:
        raise ValueError(f"{exc}; run fl-mcp-install") from None


def did_you_mean(lib: Library, wanted: str, kind: LoadKind) -> str:
    """" Did you mean ...?" naming the closest library paths of ``kind``, or "".

    A bare name ("909 Kick") is compared with names, a path with paths, so a guessed
    name and a mistyped path both find the sound that exists."""
    by_name = "/" not in wanted.replace("\\", "/")
    keys = {(s.name if by_name else s.path).casefold(): s.path for s in listing(lib) if s.kind == kind}
    close = difflib.get_close_matches(wanted.casefold(), list(keys), n=3, cutoff=0.6)
    return " Did you mean " + " or ".join(repr(keys[c]) for c in close) + "?" if close else ""


def resolve(lib: Library, sound: str, kind: LoadKind) -> Path:
    """The file for a library sound's ``path`` (as ``search`` lists it), checked.

    Raises ValueError when the path leaves its folder, has the wrong kind of file,
    or does not exist (naming the closest sounds that do).
    """
    relative = PurePosixPath(sound.replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{sound!r} is not a library sound path; use a path from fl.sounds()")
    tops, suffixes = ((PRESETS_DIR,), PRESET_SUFFIXES) if kind == "preset" else (SAMPLE_TOPS, SAMPLE_SUFFIXES)
    if not relative.parts or relative.parts[0] not in tops or relative.suffix.lower() not in suffixes:
        mine = " or a file you wrote" if kind == "sample" else ""
        # A render lands in the run's renders folder, not the working folder: a bare "mix.wav"
        # after fl.render("mix.wav") is not there (two showcase runs, 2026-11-15).
        render = " A render is read through the Render fl.render returned." if kind == "sample" else ""
        raise ValueError(
            f"{sound!r} is not a {kind} in the library{mine}; use one from fl.sounds().{render}"
            f"{did_you_mean(lib, sound, kind)}"
        )
    if relative.parts[0] == USER_DIR:
        if len(relative.parts) < 3 or relative.suffix.lower() not in user_sounds.USER_SAMPLE_SUFFIXES:
            raise ValueError(f"{sound!r} is not a library sound path; use a path from fl.sounds()")
        alias = relative.parts[1]
        roots = {} if lib.user is None else user_sounds.load_roots(lib.user)
        user_root = roots.get(alias)
        if user_root is None or not user_sounds.is_safe_sample_root(user_root):
            raise ValueError(
                f"no user sample folder {alias!r} is registered for {sound!r}."
                f"{did_you_mean(lib, sound, kind) or ' Search fl.sounds() for one.'}"
            )
        path = user_root.joinpath(*relative.parts[2:])
        if not path.resolve().is_relative_to(user_root.resolve()):
            raise ValueError(f"{sound!r} is not a library sound path; use a path from fl.sounds()")
        if not path.is_file():
            raise ValueError(
                f"user folder {alias!r} has no {kind} at {sound!r}."
                f"{did_you_mean(lib, sound, kind) or ' Search fl.sounds() for one.'}"
            )
        return path
    root = lib.root(relative.parts[0])
    path = root.joinpath(*relative.parts)
    # A part like "D:x.wav" makes a Windows path leave the folder; only a path inside it is a library sound.
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{sound!r} is not a library sound path; use a path from fl.sounds()")
    if not path.is_file():
        where = "the CC0 packs have" if relative.parts[0] == PACKS_DIR else "FL has"
        raise ValueError(f"{where} no {kind} at {sound!r}.{did_you_mean(lib, sound, kind) or ' Search fl.sounds() for one.'}")
    return path


def preset_role(sound: str) -> tuple[Literal["instrument", "effect"], str]:
    """What a stock preset path is for, and its plugin: ``Plugin presets/Generators/<plugin>/...``
    is an instrument, ``Plugin presets/Effects/<plugin>/...`` an effect.

    Raises ValueError for any other group (VST presets: which plugin and role they
    load as was not checked live).
    """
    parts = PurePosixPath(sound.replace("\\", "/")).parts
    if len(parts) < 4 or parts[0] != PRESETS_DIR or parts[1] not in PRESET_GROUPS:
        raise ValueError(f"{sound!r} is not an instrument or effect preset FL ships; VST presets cannot be loaded")
    return PRESET_GROUPS[parts[1]], parts[2]
