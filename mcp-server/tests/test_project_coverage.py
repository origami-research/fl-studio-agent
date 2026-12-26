"""A saved file proves only what could be decoded from its bytes."""

import json
import logging
from pathlib import Path

from fl_re import project_coverage as coverage

FIXTURE = Path(__file__).parent / "fixtures" / "five-channel-session.flp"


def test_actual_fl25_file_no_host_no_path_no_double_count(tmp_path, capsys):
    song = tmp_path / "private.FLP"
    raw = FIXTURE.read_bytes()
    song.write_bytes(raw)
    assert coverage.main([str(song), str(tmp_path), "--require", "25"]) == 0
    output = capsys.readouterr().out
    assert "private" not in output and str(tmp_path) not in output
    report = json.loads(output)
    assert report["scope"] == "saved_score"
    assert report["versions"]["25.1.99.5087"]["channels"] == 5
    assert report["duplicates"] == 1 and song.read_bytes() == raw


def test_missing_version_empty_and_broken_inputs_cannot_pass(tmp_path, capsys):
    assert coverage.main([str(FIXTURE), "--require", "24"]) == 1
    assert json.loads(capsys.readouterr().out)["missing"] == [24]
    assert coverage.main([str(tmp_path)]) == 1
    capsys.readouterr()
    (tmp_path / "broken.flp").write_bytes(b"FLhd")
    assert coverage.main([str(tmp_path), str(FIXTURE)]) == 1
    assert json.loads(capsys.readouterr().out)["rejected"] == 1


def test_warning_prevents_clean_coverage(monkeypatch, capsys):
    read = coverage.flpkit.read

    def partial(path):
        logging.getLogger("flpkit").warning("skipped record")
        return read(path)

    monkeypatch.setattr(coverage.flpkit, "read", partial)
    assert coverage.main([str(FIXTURE), "--require", "25"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["missing"] == [25]
    assert report["versions"] == {"25.1.99.5087": {"partial": 1}}


def test_event_probe_requires_unique_observed_width():
    def project(data):
        return b"FLhd\x06\0\0\0" + bytes(6) + b"FLdt" + len(data).to_bytes(4, "little") + data

    probe = coverage.candidate_widths
    assert probe(project(bytes([172, 7])), 172) == [1]
    assert probe(project(bytes([172, 7, 1])), 172) == [2]
    assert probe(project(bytes([172, 7, 192, 255, 255])), 172) == [4]
    # A valid tempo event can disappear into a longer preceding payload.
    assert probe(project(bytes([172, 7, 156, 192, 212, 1, 0])), 172) == [1, 4]
    assert probe(project(bytes([172])), 172) == []
    assert probe(project(bytes([2, 0])), 172) is None


def test_probe_never_succeeds_without_evidence(capsys):
    assert coverage.main([str(FIXTURE), "--probe-event", "172"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["event"] == 172 and report["widths"] == []


def test_probe_reports_both_unique_and_ambiguous_inputs(tmp_path, capsys):
    base = FIXTURE.read_bytes()

    def emit(name, tail):
        data = base[22:] + bytes(tail)
        (tmp_path / name).write_bytes(base[:18] + len(data).to_bytes(4, "little") + data)

    emit("a.flp", [172, 7])
    args = [str(tmp_path), "--probe-event", "172"]
    assert coverage.main(args) == 0
    assert json.loads(capsys.readouterr().out)["widths"] == [{"bytes": [1], "files": 1}]
    emit("b.flp", [172, 7, 156, 192, 212, 1, 0])
    assert coverage.main(args) == 1
    assert json.loads(capsys.readouterr().out)["widths"] == [
        {"bytes": [1], "files": 1}, {"bytes": [1, 4], "files": 1},
    ]
