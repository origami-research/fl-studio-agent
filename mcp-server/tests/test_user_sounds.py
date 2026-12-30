"""Tests for user-registered sample folders (user_sounds, fl-mcp-samples, User/<Alias>/... in fl.sounds)."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path

import numpy as np
import pytest
import soundfile
from session_fakes import make_session

from fl_mcp import errors, sdk, sound_index, sound_model, user_sounds
from fl_mcp import sounds as sounds_mod
from fl_mcp.core import shared_file


def _unit(i: int) -> np.ndarray:
    v = np.zeros(512, np.float32)
    v[i] = 1.0
    return v


def _write_tone_wav(path: Path, freq_hz: float = 440.0, seconds: float = 0.5, rate: int = 22050) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.arange(int(seconds * rate)) / rate
    samples = (0.5 * np.sin(2 * np.pi * freq_hz * t) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())
    path.write_bytes(buf.getvalue())


class _FakeClapEncoder:
    def __init__(self) -> None:
        self.audio_calls = 0
        self.text_calls: list[str] = []

    def unavailable(self) -> str | None:
        return None

    def audio(self, samples: np.ndarray, sample_rate: int) -> np.ndarray:
        self.audio_calls += 1
        # Higher energy / longer files get different unit directions for deterministic ranking.
        return _unit(1) if len(samples) / sample_rate < 1.0 else _unit(2)

    def text(self, query: str) -> np.ndarray:
        self.text_calls.append(query)
        q = query.casefold()
        if "kick" in q:
            return _unit(1)
        if "loop" in q:
            return _unit(2)
        return _unit(3)


class _UnavailableClapEncoder:
    def unavailable(self) -> str | None:
        return "the sound model is not installed (missing in test)"

    def audio(self, samples: np.ndarray, sample_rate: int) -> np.ndarray:
        raise sound_model.ModelMissing("not installed")

    def text(self, query: str) -> np.ndarray:
        raise sound_model.ModelMissing("not installed")


@pytest.fixture
def env_dirs(tmp_path, monkeypatch):
    """Isolated stock, packs, search, and user-sounds directories."""
    stock = tmp_path / "Patches"
    packs = tmp_path / "sounds"
    search = tmp_path / "sound-search"
    user_store = tmp_path / "app-data" / "user-sounds"
    app_data = tmp_path / "app-data"
    for d in (stock, packs, search, app_data):
        d.mkdir(parents=True, exist_ok=True)

    _write_tone_wav(stock / "Packs/Drums/Kicks/Stock Kick.wav", freq_hz=60.0, seconds=0.4)
    _write_tone_wav(packs / "CC0/VCSL/Drums/CC0 Snare.wav", freq_hz=220.0, seconds=0.4)

    monkeypatch.setattr(sounds_mod, "fl_patches_dir", lambda: stock)
    monkeypatch.setattr(sounds_mod, "sound_library_dir", lambda: packs)
    monkeypatch.setattr(sounds_mod, "sound_search_dir", lambda: search)
    monkeypatch.setattr(sounds_mod, "user_sounds_dir", lambda: user_store)
    monkeypatch.setattr(user_sounds, "user_sounds_dir", lambda: user_store)
    monkeypatch.setattr(user_sounds, "sound_search_dir", lambda: search)
    monkeypatch.setattr(user_sounds, "app_data_root", lambda: app_data)
    return {"stock": stock, "packs": packs, "search": search, "user": user_store, "app_data": app_data}


@pytest.mark.parametrize("command", ["add", "remove"])
def test_sample_folder_changes_wait_for_the_previous_writer(command, env_dirs, monkeypatch, capsys):
    store = env_dirs["user"]
    original = env_dirs["stock"]
    user_sounds.add_root(original, name="Stock", index=False)
    args = ["remove", "Stock"] if command == "remove" else ["add", str(env_dirs["packs"]), "--name", "Kit", "--no-index"]
    monkeypatch.setattr(shared_file, "LOCK_SECONDS", 0)
    with shared_file.locked(store / "roots.json"):
        assert user_sounds.main([*args, "--json"]) == 1
        failure = json.loads(capsys.readouterr().out)
        assert not failure["ok"] and "locked" in failure["error"]
        assert user_sounds.load_roots() == {"Stock": original.resolve()}
        user_sounds.save_roots({"Stock": original.resolve(), "Other": env_dirs["search"]})

    assert user_sounds.main(args) == 0
    assert set(user_sounds.load_roots()) == ({"Other"} if command == "remove" else {"Stock", "Other", "Kit"})


def test_sample_cli_reports_an_unreadable_registry_without_replacing_it(env_dirs, capsys):
    path = env_dirs["user"] / "roots.json"
    path.parent.mkdir()
    path.write_text("{torn", encoding="utf-8")
    assert user_sounds.main(["add", str(env_dirs["packs"]), "--no-index", "--json"]) == 1
    failure = json.loads(capsys.readouterr().out)
    assert not failure["ok"] and "roots.json" in failure["error"] and "delete" not in failure["error"]
    assert path.read_text(encoding="utf-8") == "{torn"


def test_cli_add_list_sync_remove_and_alias_deduplication(tmp_path, env_dirs, monkeypatch, capsys):
    encoder = _FakeClapEncoder()
    monkeypatch.setattr(sound_model, "encoder", lambda _folder: encoder)

    pack_a = tmp_path / "kits_a" / "Drums"
    pack_b = tmp_path / "kits_b" / "Drums"
    _write_tone_wav(pack_a / "Kicks" / "Punchy Kick.wav", freq_hz=55.0, seconds=0.3)
    (pack_a / "Snares").mkdir(parents=True, exist_ok=True)
    soundfile.write(pack_a / "Snares" / "Tight Snare.flac", np.zeros((4410, 1), dtype=np.float32), 22050)
    (pack_a / ".DS_Store").write_bytes(b"junk")
    (pack_a / "._Hidden.wav").write_bytes(b"appledouble")
    (pack_a / "notes.txt").write_text("ignore", encoding="utf-8")
    _write_tone_wav(pack_b / "Loops" / "House DrumLoop.wav", freq_hz=110.0, seconds=4.0)

    # 1. Add first folder (default alias: Drums).
    assert user_sounds.main(["add", str(pack_a), "--json"]) == 0
    added_a = json.loads(capsys.readouterr().out)
    assert added_a["ok"] is True
    assert added_a["alias"] == "Drums"
    assert added_a["files"] == 2
    assert added_a["indexed"] == 2
    assert added_a["mode"] == "sound"
    assert encoder.audio_calls == 2

    # 2. Add second folder with same basename -> deduplicates to Drums-2, reuses Drums's 2 files!
    assert user_sounds.main(["add", str(pack_b), "--json"]) == 0
    added_b = json.loads(capsys.readouterr().out)
    assert added_b["alias"] == "Drums-2"
    assert added_b["files"] == 1
    assert added_b["indexed"] == 1
    assert added_b["reused"] == 2
    assert encoder.audio_calls == 3

    # 3. List shows both registered folders and index counts.
    assert user_sounds.main(["list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [r["alias"] for r in listed["roots"]] == ["Drums", "Drums-2"]
    assert [r["indexed"] for r in listed["roots"]] == [2, 1]
    assert [r["embedded"] for r in listed["roots"]] == [2, 1]

    # 4. Sync with no disk changes reuses all 3 files without decoding or calling encoder.audio.
    before_calls = encoder.audio_calls
    assert user_sounds.main(["sync", "--json"]) == 0
    synced = json.loads(capsys.readouterr().out)
    assert (synced["total"], synced["indexed"], synced["reused"], synced["removed"]) == (3, 0, 3, 0)
    assert encoder.audio_calls == before_calls

    # 5. Modify one file, add one .aiff file, and delete one file -> incremental sync touches only changes.
    _write_tone_wav(pack_a / "Kicks" / "Punchy Kick.wav", freq_hz=65.0, seconds=0.6)
    (pack_a / "Hats").mkdir(parents=True, exist_ok=True)
    soundfile.write(pack_a / "Hats" / "Crisp Hat.aiff", np.zeros((2205, 1), dtype=np.float32), 22050)
    (pack_a / "Snares" / "Tight Snare.flac").unlink()

    assert user_sounds.main(["sync", "--json"]) == 0
    resynced = json.loads(capsys.readouterr().out)
    assert resynced["indexed"] == 2  # modified Punchy Kick.wav + added Crisp Hat.aiff
    assert resynced["reused"] == 1   # unchanged House DrumLoop.wav
    assert resynced["removed"] == 1  # deleted Tight Snare.flac
    assert encoder.audio_calls == before_calls + 2

    # 6. Remove first folder by path and second by alias -> prunes index without touching encoder.
    assert user_sounds.main(["remove", str(pack_a), "--json"]) == 0
    rem_a = json.loads(capsys.readouterr().out)
    assert rem_a["alias"] == "Drums" and rem_a["removed"] == 2
    assert encoder.audio_calls == before_calls + 2

    assert user_sounds.main(["remove", "Drums-2", "--json"]) == 0
    rem_b = json.loads(capsys.readouterr().out)
    assert rem_b["alias"] == "Drums-2" and rem_b["removed"] == 1
    assert user_sounds.load_roots() == {}


def test_graceful_fallback_without_clap_weights_and_later_upgrade_on_sync(tmp_path, env_dirs, monkeypatch):
    """Without CLAP weights (e.g. fresh checkout or offline unit test), indexing still computes
    acoustic measure() (pitch, decay, brightness, seconds, loop BPM) and fl.sounds searches by
    name; once CLAP weights become available, sync upgrades the rows with embeddings."""
    monkeypatch.setattr(sound_model, "encoder", lambda _folder: _UnavailableClapEncoder())

    folder = tmp_path / "MySamples"
    _write_tone_wav(folder / "A440 Lead.wav", freq_hz=440.0, seconds=0.5)
    _write_tone_wav(folder / "Loops" / "Techno Loop.wav", freq_hz=110.0, seconds=4.0)

    report = user_sounds.add_root(folder, name="Vault")
    assert report["mode"] == "name" and report["indexed"] == 2

    lib = sounds_mod.library()
    hits = sounds_mod.search(lib, "A440 Lead")
    assert len(hits) == 1
    hit = hits[0]
    assert hit.path == "User/Vault/A440 Lead.wav"
    assert hit.score is None
    assert hit.pitch == pytest.approx(69.0, abs=0.3)
    assert hit.seconds == pytest.approx(0.5, abs=0.01)

    loops = sounds_mod.search(lib, "loop 120 bpm")
    assert [s.path for s in loops] == ["User/Vault/Loops/Techno Loop.wav"]
    assert loops[0].bpm == 120.0
    assert loops[0].pitch is None  # loops suppress steady pitch

    # Now install CLAP encoder -> sync upgrades the unchanged files to CLAP embeddings.
    clap = _FakeClapEncoder()
    monkeypatch.setattr(sound_model, "encoder", lambda _folder: clap)
    upgraded = user_sounds.sync_roots()
    assert upgraded["mode"] == "sound" and upgraded["indexed"] == 2
    idx = user_sounds.load_index()
    assert idx is not None and idx.any_embedded


def test_user_samples_merge_into_fl_sounds_ranking_and_read_wav_and_load(tmp_path, env_dirs, monkeypatch):
    """User/<Alias>/... ranks alongside stock and CC0 sounds under by='both'|'name'|'sound',
    like= reference matching, fl.read_wav, and session.sound_file."""
    clap = _FakeClapEncoder()
    monkeypatch.setattr(sound_model, "encoder", lambda _folder: clap)

    # Build a stock index so both stock + user indexes are merged simultaneously.
    stock_rows = [
        ("Packs/Drums/Kicks/Stock Kick.wav", _unit(1) * 0.5 + _unit(3) * 0.866, {"seconds": 0.4, "pitch": None, "decay": 0.2, "brightness": 120.0, "low": 0.9, "high": 0.0}),
        ("CC0/VCSL/Drums/CC0 Snare.wav", _unit(3), {"seconds": 0.4, "pitch": None, "decay": 0.2, "brightness": 500.0, "low": 0.2, "high": 0.1}),
    ]
    sound_index.write(
        env_dirs["search"] / sound_index.INDEX_FILE,
        stock_rows,
        {"fl_build": "26.1"},
        lambda p: clap.text(sounds_mod.name_text(p)),
    )

    splice = tmp_path / "SplicePack"
    _write_tone_wav(splice / "Drums" / "Analog Kick.wav", freq_hz=55.0, seconds=0.35)
    _write_tone_wav(splice / "Loops" / "Groove Loop.wav", freq_hz=110.0, seconds=4.0)
    user_sounds.add_root(splice, name="Splice")

    session, _ = make_session()
    fl = sdk.connect(session)

    # by="sound": User/Splice/Drums/Analog Kick.wav has exact unit(1) embedding (> Stock Kick's 0.5).
    by_sound = fl.sounds("heavy kick", by="sound", limit=5)
    assert by_sound[0].path == "User/Splice/Drums/Analog Kick.wav"
    assert "Packs/Drums/Kicks/Stock Kick.wav" in [s.path for s in by_sound]

    # by="both": naming "analog kick" puts User/Splice/Drums/Analog Kick.wav first with score + measurements.
    by_both = fl.sounds("analog kick", by="both", limit=5)
    assert by_both[0].path == "User/Splice/Drums/Analog Kick.wav"
    assert by_both[0].score is not None and by_both[0].seconds == pytest.approx(0.35, abs=0.02)

    # by="name": finds user sound by alias or filename words (most words first), score is None.
    by_name = fl.sounds("Splice Groove", by="name")
    assert [s.path for s in by_name] == [
        "User/Splice/Loops/Groove Loop.wav",
        "User/Splice/Drums/Analog Kick.wav",
    ]
    assert all(s.score is None for s in by_name) and by_name[0].bpm == 120.0

    # like= reference using a User/... library path uses its cached index embedding and excludes itself.
    similar = fl.sounds(like="User/Splice/Drums/Analog Kick.wav", limit=3)
    assert "User/Splice/Drums/Analog Kick.wav" not in [s.path for s in similar]
    assert similar[0].path == "Packs/Drums/Kicks/Stock Kick.wav"

    # fl.read_wav resolves both string "User/..." and Sound objects through session.sound_file.
    assert sounds_mod.is_library_path("User/Splice/Drums/Analog Kick.wav")
    frames_str, sr_str = fl.read_wav("User/Splice/Drums/Analog Kick.wav")
    frames_obj, sr_obj = fl.read_wav(by_both[0])
    assert sr_str == sr_obj == 22050
    assert np.array_equal(frames_str, frames_obj) and frames_str.shape[0] > 1000

    # Doctor search_mode notes both stock and user sample counts.
    assert sounds_mod.search_mode(sounds_mod.library()) == "by sound: 2 sounds indexed for FL 26.1 (+ 2 user samples)"


def test_rejects_dangerous_roots_bad_aliases_path_traversal_and_escaping_symlinks(tmp_path, env_dirs, monkeypatch, capsys):
    fake_home = tmp_path / "fake-home"
    (fake_home / ".ssh").mkdir(parents=True)
    safe_pack = fake_home / "Music" / "MyPack"
    _write_tone_wav(safe_pack / "Kick.wav", freq_hz=60.0, seconds=0.2)

    outside = tmp_path / "outside-secret"
    outside.mkdir()
    secret_wav = outside / "Secret.wav"
    _write_tone_wav(secret_wav, freq_hz=440.0, seconds=0.2)

    # Plant a symlink inside safe_pack pointing outside safe_pack.
    (safe_pack / "Escaped.wav").symlink_to(secret_wav)

    # 1. Dangerous roots are rejected: /, home itself, parent of home, ~/.ssh, app_data_root, parent of app_data_root.
    for forbidden in (
        Path("/"),
        fake_home,
        fake_home.parent,
        fake_home / ".ssh",
        env_dirs["app_data"],
        env_dirs["user"],
        Path("/etc"),
    ):
        if forbidden.exists():
            with pytest.raises(ValueError, match="refusing to register"):
                user_sounds.validate_sample_root(
                    forbidden,
                    home=fake_home,
                    app_data=env_dirs["app_data"],
                    environ={"USERPROFILE": str(fake_home), "HOME": str(fake_home)},
                )

    # Windows SYSTEMROOT / USERPROFILE env checks also reject matching directories.
    fake_win = tmp_path / "Windows"
    (fake_win / "System32").mkdir(parents=True)
    with pytest.raises(ValueError, match="refusing to register"):
        user_sounds.validate_sample_root(
            fake_win / "System32",
            home=fake_home,
            app_data=env_dirs["app_data"],
            environ={"SYSTEMROOT": str(fake_win)},
        )

    # CLI exits non-zero with structured JSON on forbidden root.
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    assert user_sounds.main(["add", str(fake_home), "--json"]) == 1
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False and "home folder" in err["error"]

    # 2. Bad aliases are rejected.
    for bad_alias in ("", "  ", ".", "..", "a/b", r"a\b", "../escape", "D:pack", "CON"):
        with pytest.raises(ValueError, match="invalid sample folder alias"):
            user_sounds.validate_alias(bad_alias)

    # 3. Safe subfolder inside home registers cleanly, and escaping symlink is ignored & refused!
    monkeypatch.setattr(sound_model, "encoder", lambda _folder: _UnavailableClapEncoder())
    user_sounds.add_root(safe_pack, name="MyPack")

    listed_paths = [s.path for s in sounds_mod.listing(sounds_mod.library()) if s.path.startswith("User/")]
    assert listed_paths == ["User/MyPack/Kick.wav"]  # Escaped.wav symlink outside root is excluded

    session, _ = make_session()
    fl = sdk.connect(session)
    for bad_path in (
        "User/MyPack/../../outside-secret/Secret.wav",
        "User/MyPack/../Secret.wav",
        "User/MyPack/Escaped.wav",
        "User/UnknownAlias/Kick.wav",
        "User/MyPack",
    ):
        with pytest.raises(errors.ToolError) as caught:
            fl.read_wav(bad_path)
        assert caught.value.category == "invalid_argument"
