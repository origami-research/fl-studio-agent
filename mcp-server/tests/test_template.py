from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path
from sysconfig import get_path

import flpkit
from flpkit import codec
from flpkit.codec import Stream
from flpkit.formats import ShowInfoFormat
from flpkit.formats.playlist import EVENT_PLAYLIST, PlaylistFormat

from fl_mcp import flp, make_agent_project
from fl_mcp.session import preview
from fl_mcp.template import main as template_main
from fl_mcp.template import template_path

TEMPLATE_SHA256 = "0c000692e6651a633668924b74c00d15990f94387f4f74cb057ae08871543027"

# Record bytes 24-31 (the cut window) as FL itself saves a pattern clip that was never
# resized: FL sizes such a clip from its pattern and regrows it whenever the pattern grows.
# An explicit window (0..length) pins the clip, so Full-song renders stop at it.
AUTO_LENGTH_WINDOW = b"\xff" * 8


def _template_command() -> str:
    scripts_dir = get_path("scripts")
    assert scripts_dir is not None
    return str(Path(scripts_dir) / "fl-mcp-template")


def test_packaged_template_has_pattern_one_on_the_playlist():
    project = flp.read(template_path())

    assert project.ppq == 48  # the stock template it is built from (scripts/build_session_template.py)
    assert project.playlist == (
        flp.FlpPlaylistItem(
            position=0, length=16 * 48, track=1, pattern=1, channel=None, arrangement=0
        ),
    )
    assert project.notes == ()


def test_template_clip_follows_pattern_one_length():
    data = template_path().read_bytes()
    (payload,) = [data[off : off + size] for event, off, size in Stream(data) if event == EVENT_PLAYLIST]
    (clip,) = PlaylistFormat().decode(payload, ppq=48)

    assert clip.pattern == 1
    assert clip.tail[8:16] == AUTO_LENGTH_WINDOW


# The palette, in rack order (docs/07). Each channel has a line in the project's notes, which
# get_scene and fl.channels show the model: the demo's models put chords on a bass synth when
# nothing said which channel was which (2026-10-28).
PALETTE = [
    "Kick", "Snare", "Clap", "Hat", "Open Hat", "Perc", "Crash", "Cowbell", "808", "Bass", "Synth Bass", "Piano",
    "E-Piano", "Strings", "Pad", "Choir", "Brass", "Woodwinds", "Sax", "Guitar", "Lead", "Pluck",
    "Synth 1", "Synth 2", "Sampler 1", "Sampler 2", "Sampler 3", preview.AUDITION_CHANNEL,
]


def test_every_palette_channel_says_what_it_is_for():
    names = [c.name for c in flp.read(template_path()).channels]
    guide = flp.project_guide(template_path(), names)

    assert names == PALETTE
    assert set(guide.about) == set(PALETTE)
    assert "sampler" in guide.about["Kick"] and "MIDI 60 sounds C4 on Piano" in guide.notes
    # How a sampler pitches its sample is help(Channel.load)'s fact (model text standard R2).
    assert "own pitch" not in guide.notes
    assert "MIDI 36-96" in guide.about["Bass"] and "MIDI 24-72" in guide.about["Sax"]
    assert "fl.audition" in guide.about[preview.AUDITION_CHANNEL]
    assert "Drum Bus" in guide.notes


# The audit of 0.1.14: the notes prescribed a genre ("the drift phonk lead", "for house and
# electronic music"), a song structure ("the whole song lives in Pattern 1", which fl.new_pattern
# and Pattern.place contradict) and a workflow ("choose each part by how it sounds with fl.sounds").
# Model-facing text states facts only (owner, 2026-11-16).
NOT_FACTS = re.compile(
    r"\b(?:phonk|house|trap|jazz|funk|lo-?fi|soul|pop|rock|cinematic|epic|electronic|hooks?|comping|"
    r"choose|grows as you write|whole song|write no|use it|good for|suits?)\b|\bfor (?!its\b)\w+ (?:music|parts|chords|leads)|fl\.(?!audition\b)",
    re.IGNORECASE,
)


def test_the_projects_notes_state_facts_and_nothing_else():
    names = [c.name for c in flp.read(template_path()).channels]
    guide = flp.project_guide(template_path(), names)

    for text in (guide.notes, *guide.about.values()):
        assert not NOT_FACTS.search(text), text


# FL 2026 event ids: a channel starts at 64; it names its insert in 22 (byte) and, for a
# Sampler, again in 104 (word), which is the one FL plays it into; an insert's name (204)
# comes before its flags (236); the arrangements (99) follow the channels.
CHAN_NEW, CHAN_INSERT, CHAN_INSERT_WORD, INSERT_NAME, INSERT_FLAGS, ARRANGEMENT_NEW = 64, 22, 104, 204, 236, 99


def _template_events():
    _, raw = codec.chunks(template_path().read_bytes())
    return [(event, bytes(raw[off : off + size])) for event, off, size in Stream(raw)]


def _palette_channels(events):
    start_mixer = next(i for i, (event, _) in enumerate(events) if event == INSERT_FLAGS)
    starts = [i for i, (event, _) in enumerate(events[:start_mixer]) if event == CHAN_NEW]
    end = next(i for i, (event, _) in enumerate(events) if event == ARRANGEMENT_NEW and i > starts[-1])
    for name, start, stop in zip(PALETTE, starts, [*starts[1:], end], strict=True):
        yield name, events[start:stop]


def test_palette_channels_can_sustain_chords_independently():
    # The donor sub bass muted earlier notes in a chord and shared cut group 4
    # across instruments. Check both settings on every packaged channel.
    cut_groups, polyphony = 132, 221
    for name, span in _palette_channels(_template_events()):
        channel = dict(span)
        assert channel[cut_groups] == bytes(4), name  # cut and cut by
        voices = channel[polyphony]
        assert voices[:4] == bytes(4) and voices[8:] == b"\0", name  # unlimited, no mono/porta


def test_every_palette_channel_plays_into_the_mixer_track_named_like_it():
    """fl.channels showed Cowbell and Sampler 1-3 on mixer track 19 (Choir) while the
    mixer named tracks 10 and 20-22 after them: the Sampler shell's own insert word was
    left in (#328). Each insert record must name the channel's own track."""
    events = _template_events()
    opens = [i for i, (event, _) in enumerate(events) if event == INSERT_FLAGS]
    names, previous = {}, next(i for i, (event, _) in enumerate(events) if event == ARRANGEMENT_NEW)
    for insert, at in enumerate(opens):
        found = [p for event, p in events[previous + 1 : at] if event == INSERT_NAME]
        if found:
            names[found[-1].decode("utf-16-le").rstrip("\0")] = insert
        previous = at
    routed = {}
    for name, span in _palette_channels(events):
        routed[name] = {p[0] for event, p in span if event == CHAN_INSERT}
        routed[name] |= {int.from_bytes(p, "little") for event, p in span if event == CHAN_INSERT_WORD}

    assert routed == {name: {names[name]} for name in PALETTE}


def test_the_bridge_is_the_last_master_effect():
    effects = [flpkit.effects_at(template_path(), 0, slot=slot) for slot in range(10)]

    assert [e[0].name for e in effects if e][-1] == "FL MCP Bridge"
    assert [e.name for e in effects[9]] == ["FL MCP Bridge"]


def test_the_template_references_samples_by_fl_path_and_embeds_no_audio():
    """Legal to ship: every sample is FL's own factory content, found by FL in its install;
    no audio is copied into the project (docs/07 "What it contains")."""
    data = template_path().read_bytes()
    paths = [p.decode("utf-16-le") for p in re.findall(rb"%\x00F\x00L\x00(?:[\x20-\x7e]\x00){8,}", data)]
    paths += [p.decode("ascii") for p in re.findall(rb"%FL[\x20-\x7e]{8,}", data)]  # DirectWave's own paths

    assert paths and all(p.startswith(("%FLStudioFactoryData%", "%FLStudioData%")) for p in paths)
    assert b"RIFF" not in data and b"WAVEfmt" not in data and b"OggS" not in data


def test_the_template_does_not_hold_fl_at_its_project_info_on_open():
    assert codec.read(template_path(), ShowInfoFormat(), codec.Target()) == [False]


def test_template_console_script_prints_the_packaged_template_path_and_sha():
    path_result = subprocess.run(
        [_template_command()], capture_output=True, check=True, text=True
    )
    resolved = Path(path_result.stdout.strip())

    assert path_result.stdout == f"{resolved}\n"
    assert resolved.is_file()
    assert hashlib.sha256(resolved.read_bytes()).hexdigest() == TEMPLATE_SHA256

    sha_result = subprocess.run(
        [_template_command(), "--sha"], capture_output=True, check=True, text=True
    )
    assert sha_result.stdout == f"{TEMPLATE_SHA256}\n"


def test_make_agent_project_copies_the_packaged_template(monkeypatch, tmp_path):
    destination = tmp_path / "agent.flp"
    monkeypatch.setattr(make_agent_project, "destination", lambda: destination)

    assert make_agent_project.create(force=True) == destination
    assert destination.read_bytes() == template_path().read_bytes()


def test_fresh_starter_uses_fls_folder_and_never_replaces_saved_projects(monkeypatch, tmp_path, capsys):
    settings = tmp_path / "Music" / "Image-Line" / "FL Studio" / "Settings"
    settings.mkdir(parents=True)
    monkeypatch.setattr(make_agent_project.flpaths, "primary_settings_dir", lambda: settings)
    first = make_agent_project.create()
    first.write_bytes(b"my song")
    assert make_agent_project.create() == first  # repeating setup
    assert template_main(["--new-project"]) == 0
    second = Path(capsys.readouterr().out.strip())
    assert second == first.with_stem("FLMCP Agent 2")
    assert second.read_bytes() == template_path().read_bytes()
    second.write_bytes(b"another song")
    third = make_agent_project.new_project()
    assert third == first.with_stem("FLMCP Agent 3")
    assert first.read_bytes() == b"my song" and second.read_bytes() == b"another song"
    assert third.read_bytes() == template_path().read_bytes()


def test_failed_starter_copy_leaves_no_partial_song(monkeypatch, tmp_path):
    import pytest

    target = tmp_path / "Song.flp"
    monkeypatch.setattr(make_agent_project, "destination", lambda: target)
    monkeypatch.setattr(make_agent_project, "template_path", lambda: tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        make_agent_project.new_project()
    assert not target.exists()
