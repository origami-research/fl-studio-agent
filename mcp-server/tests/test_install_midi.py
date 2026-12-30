"""Tests for install.configure_midi reg.xml editing.

Covers the safety contract: idempotent, normalizes both ports, preserves unrelated
settings, and WARNs (never corrupts) on unexpected shapes -
including the reproduced cross-key overreach the audit flagged as CRITICAL.
"""

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

from fl_mcp.controller_version import controller_script_bytes
from fl_mcp.fl import install


@pytest.fixture(autouse=True)
def closed_fl(monkeypatch):
    monkeypatch.setattr(install, "fl_process_running", lambda: False)


@pytest.fixture
def reg(tmp_path, monkeypatch):
    p = tmp_path / "reg.xml"
    # Exercise this XML fixture even on Windows or while the developer has FL open.
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    monkeypatch.setattr(install, "reg_xml_path", lambda: p)
    return p


# reg.xml as FL 2026 for macOS writes it, cut to the keys the install touches.
FRESH = """<?xml version="1.0"?>
<XMLReg>
  <Key Name="Key1">
    <Key Name="HKEY_CURRENT_USER">
      <Key Name="Software">
        <Key Name="Image-Line">
          <Key Name="FL Studio 26">
            <Key Name="General">
              <Value Name="Run counter" Type="2">122</Value>
              <Key Name="StepSeqForm">
                <Value Name="AutoSwitchChanFilter" Type="2">1</Value>
              </Key>
            </Key>
            <Key Name="Devices">
              <Key Name="MIDI input">
              </Key>
              <Key Name="MIDI output">
              </Key>
            </Key>
          </Key>
        </Key>
      </Key>
    </Key>
  </Key>
</XMLReg>"""
FL_26 = ("Key1", "HKEY_CURRENT_USER", "Software", "Image-Line", "FL Studio 26")


def _values(text, path):
    """The values of the reg.xml key at path, parsed as XML."""
    node = ET.fromstring(text)
    for name in path:
        node = next(key for key in node.findall("Key") if key.get("Name") == name)
    return {value.get("Name"): value.text for value in node.findall("Value")}


def test_fresh_insert(reg):
    reg.write_text(FRESH, encoding="utf-8")
    status = install.configure_midi((26,))
    assert status.status == "OK"
    text = reg.read_text()
    assert text.count('<Key Name="FLMCP Req">') == 1
    assert text.count('<Key Name="FLMCP Res">') == 1
    assert f'<Value Name="Port" Type="2">{install.CONTROL_PORT}</Value>' in text


def test_mac_setup_respects_disabled_global_midi(reg):
    from fl_mcp.fl.device_plan import PlanError, _midi_xml

    off = '<Value Name="Enable MIDI output" Type="2">0</Value>'
    text = FRESH.replace('<Key Name="General">', '<Key Name="General">' + off)
    reg.write_text(text, encoding="utf-8")
    with pytest.raises(PlanError, match="MIDI") as problem:
        _midi_xml(reg.read_bytes(), 26)
    assert problem.value.code == "midi_disabled"
    assert install.configure_midi((26,)).status != "OK"
    assert reg.read_bytes() == text.encode()
    assert not reg.with_name("reg.xml.bak").exists()


def test_plan_initializes_missing_midi_output_idempotently(reg):
    from fl_mcp.fl.device_plan import _midi_xml

    original = FRESH.replace('<Key Name="General">', '<Key Name="General"><Value Name="Enable MIDI input" Type="2">0</Value>')
    planned = _midi_xml(original.encode(), 26)
    general = _values(planned, (*FL_26, "General"))
    assert general["Enable MIDI input"] == "0"
    assert general["Enable MIDI output"] == "1"
    assert _midi_xml(planned, 26) == planned
    assert not reg.exists()


def test_turns_off_the_rack_filter_switch_that_hides_channels_after_a_placement(reg):
    """With it on, placing an audio clip leaves FL's rack on its "Audio clips"
    group, where no other channel can be selected for a note write."""
    reg.write_text(FRESH, encoding="utf-8")
    assert install.configure_midi((26,)).status == "OK"
    assert _values(reg.read_text(), (*FL_26, "General", "StepSeqForm")) == {"AutoSwitchChanFilter": "0"}


def test_creates_the_rack_option_key_fl_has_not_written(reg):
    reg.write_text(FRESH.replace(
        '<Value Name="AutoSwitchChanFilter" Type="2">1</Value>', ""
    ).replace('<Key Name="StepSeqForm">', '<Key Name="Unrelated">'), encoding="utf-8")
    assert install.configure_midi((26,)).status == "OK"
    text = reg.read_text()
    assert _values(text, (*FL_26, "General", "StepSeqForm")) == {"AutoSwitchChanFilter": "0"}
    assert _values(text, (*FL_26, "General")) == {
        "Run counter": "122", "Enable MIDI output": "1",
    }
    assert _values(text, (*FL_26, "General", "Unrelated")) == {}


def test_reg_xml_without_an_fl_settings_key_warns_untouched(reg):
    xml = FRESH.replace('<Key Name="FL Studio 26">', '<Key Name="Shared">')
    reg.write_text(xml, encoding="utf-8")
    assert install.configure_midi((26,)).status == "WARN"
    assert reg.read_text() == xml


def test_idempotent_and_no_dup(reg):
    reg.write_text(FRESH, encoding="utf-8")
    install.configure_midi((26,))
    install.configure_midi((26,))
    install.configure_midi((26,))
    text = reg.read_text()
    assert text.count('<Key Name="FLMCP Req">') == 1
    assert text.count('<Key Name="FLMCP Res">') == 1


def test_removes_numbered_virtual_port_duplicates_and_keeps_canonical_assignment(reg):
    reg.write_text(
        FRESH.replace(
            '<Key Name="MIDI input">',
            '''<Key Name="MIDI input">
                <Key Name="FLMCP Req #2"><Value Name="Port" Type="2">9</Value></Key>
                <Key Name="FLMCP Req #9"><Value Name="Port" Type="2">8</Value></Key>''',
        ).replace(
            '<Key Name="MIDI output">',
            '''<Key Name="MIDI output">
                <Key Name="FLMCP Res #2"><Value Name="Port" Type="2">9</Value></Key>''',
        ),
        encoding="utf-8",
    )
    before = reg.read_text(encoding="utf-8")

    status = install.configure_midi((26,))
    text = reg.read_text(encoding="utf-8")

    assert status.status == "OK"
    assert "FLMCP Req #" not in text and "FLMCP Res #" not in text
    assert text.count('<Key Name="FLMCP Req">') == 1
    assert text.count('<Key Name="FLMCP Res">') == 1
    assert reg.with_name("reg.xml.bak").read_text(encoding="utf-8") == before


def test_running_fl_leaves_its_registry_untouched(reg, monkeypatch):
    reg.write_text(FRESH, encoding="utf-8")
    monkeypatch.setattr(install, "fl_process_running", lambda: True)

    assert str(install.configure_midi((26,))).startswith("WARN FL Studio is running")
    assert reg.read_text(encoding="utf-8") == FRESH


def test_normalizes_both_ports(reg):
    reg.write_text(FRESH, encoding="utf-8")
    install.configure_midi((26,))
    # Tamper both ports to a wrong/stale value, then re-run.
    text = reg.read_text().replace(
        f'<Value Name="Port" Type="2">{install.CONTROL_PORT}</Value>',
        '<Value Name="Port" Type="2">-1</Value>',
    )
    reg.write_text(text)
    install.configure_midi((26,))
    text = reg.read_text()
    # Both FLMCP keys back to CONTROL_PORT; no stray -1 left in an FLMCP key.
    assert text.count(f'<Value Name="Port" Type="2">{install.CONTROL_PORT}</Value>') >= 2


def test_missing_reg_warns(reg):
    # reg fixture points reg_xml_path() at a nonexistent path.
    assert install.configure_midi((26,)).status == "WARN"


def test_install_controller_copies_the_versioned_source(tmp_path, monkeypatch):
    settings = tmp_path / "Settings"
    settings.mkdir()
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [settings])

    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    first = install.install_controller(install._controller_target(), defer=False)
    again = install.install_controller(install._controller_target(), defer=False)

    installed = settings / "Hardware" / install.CONTROLLER_SUBDIR / install.CONTROLLER_FILENAME
    assert installed.read_bytes() == controller_script_bytes()
    # Rerunning is the documented fix for a stale controller, so it must say what it did.
    assert first.detail.endswith("(installed)")
    assert again.detail.endswith("(already current)")


def test_rerun_leaves_an_assigned_reg_xml_and_its_backup_alone(reg):
    """A second install must not rewrite reg.xml or replace the backup of the
    user's pre-install registry with a copy of our own output."""
    reg.write_text(FRESH, encoding="utf-8")
    install.configure_midi((26,))
    backup = reg.with_name("reg.xml.bak")
    assert backup.read_text() == FRESH
    assigned = reg.read_text()

    step = install.configure_midi((26,))

    assert step.status == "OK" and "already current" in step.detail
    assert reg.read_text() == assigned
    assert backup.read_text() == FRESH


def _fake_fl(tmp_path, monkeypatch, *, stub_bridge=True):
    """An isolated FL data tree. Only Bridge integration tests supply their own transport."""
    settings = tmp_path / "Image-Line" / "FL Studio" / "Settings"
    (settings / "Piano roll scripts").mkdir(parents=True)
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [settings])
    monkeypatch.setattr(install, "piano_roll_scripts_dir", lambda: settings / "Piano roll scripts")
    monkeypatch.setattr(install, "reg_xml_path", lambda: tmp_path / "missing-reg.xml")
    monkeypatch.setattr(install, "fl_process_running", lambda: False)
    if stub_bridge:
        monkeypatch.setattr(install.bridge, "install_hosts", lambda *args: install.InstallStep(status="OK", detail="stub"))
    from fl_mcp import make_agent_project

    monkeypatch.setattr(make_agent_project.flpaths, "primary_settings_dir", lambda: settings)


def test_windows_install_checks_the_loopmidi_ports(setup_host, tmp_path, monkeypatch):
    """WinMM has no virtual ports: without loopMIDI's two ports the server can
    never reach FL, so the installer says exactly how to create them."""
    from fl_mcp.core.carriers import wire

    _fake_fl(tmp_path, monkeypatch)
    monkeypatch.setattr(install.sys, "platform", "win32")
    monkeypatch.setattr(install, "configure_midi", lambda majors: install.InstallStep(status="OK", detail="stub"))

    def missing():
        raise wire.ControlUnavailable("loopMIDI port 'FLMCP Req' is missing.")

    monkeypatch.setattr(wire, "windows_midi_control", missing)

    step = install.install_all(with_clients=False)["midi_ports"]

    assert step.status == "WARN"
    assert "FLMCP Req" in step.detail and "winget install TobiasErichsen.loopMIDI" in step.detail


def test_install_all_needs_only_the_installed_package(setup_host, tmp_path, monkeypatch, capsys):
    """The box has no repository checkout: every FL-side file must come out of
    the wheel (fl_mcp.fl_scripts), and --json is the machine-readable result
    the Windows arena install step records."""
    settings = tmp_path / "Settings"
    (settings / "Piano roll scripts").mkdir(parents=True)
    monkeypatch.setattr(install, "fl_settings_dirs", lambda: [settings])
    monkeypatch.setattr(install, "piano_roll_scripts_dir", lambda: settings / "Piano roll scripts")
    (tmp_path / "reg.xml").write_text(FRESH, encoding="utf-8")
    monkeypatch.setattr(install, "reg_xml_path", lambda: tmp_path / "reg.xml")
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install, "fl_process_running", lambda: False)

    from fl_mcp import make_agent_project

    monkeypatch.setattr(make_agent_project.flpaths, "primary_settings_dir", lambda: settings)
    # The box pins its own Bridge DLL (provision.ps1), so session-install.ps1 passes --no-bridge.
    install.main(["--json", "--no-bridge", "--no-clients"])

    steps = json.loads(capsys.readouterr().out)
    assert steps["agent_project"]["status"] == "OK"
    assert (tmp_path / "Projects" / "FLMCP Agent.flp").is_file()
    assert steps["controller_script"]["status"] == "OK"
    assert steps["midi_assignment"]["status"] == "OK"
    assert (settings / "Hardware" / "FLMCP" / "device_FLMCP.py").read_bytes() == controller_script_bytes()
    assert not (settings / "Piano roll scripts" / install.RETIRED_SCRIPT).exists()


def test_only_installed_fl_26_is_assigned_even_with_older_preferences(reg):
    fl_25 = ("Key1", "HKEY_CURRENT_USER", "Software", "Image-Line", "FL Studio 25")
    older_block = """          <Key Name="FL Studio 25">
            <Key Name="General">
              <Key Name="StepSeqForm">
                <Value Name="AutoSwitchChanFilter" Type="2">1</Value>
              </Key>
            </Key>
            <Key Name="Devices">
              <Key Name="MIDI input">
                <Key Name="FLMCP Req">
                  <Value Name="Type" Type="2">0</Value>
                  <Value Name="Port" Type="2">9</Value>
                  <Value Name="Enabled" Type="2">0</Value>
                </Key>
              </Key>
              <Key Name="MIDI output">
              </Key>
            </Key>
          </Key>
"""
    xml = FRESH.replace('          <Key Name="FL Studio 26">', older_block + '          <Key Name="FL Studio 26">')
    reg.write_text(xml, encoding="utf-8")

    first = install.configure_midi((26,))
    written = reg.read_text(encoding="utf-8")
    second = install.configure_midi((26,))

    assert first.status == "OK" and "backup written" in first.detail
    assert second.status == "OK" and "already current" in second.detail
    assert reg.read_text(encoding="utf-8") == written
    assert _values(written, (*FL_26, "Devices", "MIDI input", "FLMCP Req")) == {
        "Type": "-3",
        "ScriptFolder": install.SCRIPT_NAME,
        "IDString": "-",
        "Port": str(install.CONTROL_PORT),
        "Enabled": "1",
    }
    assert _values(written, (*FL_26, "Devices", "MIDI output", "FLMCP Res")) == {
        "Port": str(install.CONTROL_PORT),
        "IDString": "-",
    }
    assert _values(written, (*FL_26, "General", "StepSeqForm")) == {"AutoSwitchChanFilter": "0"}
    # The older FL Studio 25 subtree is left untouched.
    assert _values(written, (*fl_25, "General", "StepSeqForm")) == {"AutoSwitchChanFilter": "1"}
    assert _values(written, (*fl_25, "Devices", "MIDI input", "FLMCP Req")) == {
        "Type": "0",
        "Port": "9",
        "Enabled": "0",
    }


def test_upgrades_existing_generic_input_controller_and_verifies_full_midi_readback(reg, monkeypatch):
    generic_input = """              <Key Name="MIDI input">
                <Key Name="FLMCP Req">
                  <Value Name="Type" Type="2">0</Value>
                  <Value Name="Port" Type="2">-1</Value>
                  <Value Name="Enabled" Type="2">0</Value>
                </Key>
                <Key Name="My Real Keyboard">
                  <Value Name="Port" Type="2">7</Value>
                </Key>
              </Key>"""
    xml = FRESH.replace('              <Key Name="MIDI input">\n              </Key>', generic_input)
    reg.write_text(xml, encoding="utf-8")

    first = install.configure_midi((26,))
    written = reg.read_text(encoding="utf-8")
    second = install.configure_midi((26,))

    assert first.status == "OK" and "backup written" in first.detail
    assert second.status == "OK" and "already current" in second.detail
    assert _values(written, (*FL_26, "Devices", "MIDI input", "FLMCP Req")) == {
        "Type": "-3",
        "ScriptFolder": install.SCRIPT_NAME,
        "IDString": "-",
        "Port": str(install.CONTROL_PORT),
        "Enabled": "1",
    }
    assert _values(written, (*FL_26, "Devices", "MIDI input", "My Real Keyboard")) == {"Port": "7"}
    assert _values(written, (*FL_26, "Devices", "MIDI output", "FLMCP Res")) == {
        "Port": str(install.CONTROL_PORT),
        "IDString": "-",
    }

    # Final readback must verify the full MIDI assignment, not just FL_OPTIONS.
    reg.write_text(xml, encoding="utf-8")
    monkeypatch.setattr(
        install,
        "_place",
        lambda path, data, **kw: path.write_bytes(data.replace(install.SCRIPT_NAME.encode(), b"")),
    )
    assert install.configure_midi((26,)).status == "FAIL"


def test_session_provisioner_forwards_warm_failure_and_honors_installer_exit_code(setup_host, tmp_path, monkeypatch, capsys):
    _fake_fl(tmp_path, monkeypatch)
    ok = install.InstallStep(status="OK", detail="verified")
    monkeypatch.setattr(install, "configure_midi", lambda majors: ok)
    monkeypatch.setattr(install.sound_packs, "install", lambda: ok)
    monkeypatch.setattr(install.sound_search, "install", lambda: ok)
    monkeypatch.setattr(
        install,
        "warm",
        lambda: install.InstallStep(status="FAIL", detail="a session's first calls failed: stretch boom"),
    )

    with pytest.raises(SystemExit) as exc:
        install.main(["--json", "--no-bridge", "--no-clients"])
    assert exc.value.code == 1

    report = json.loads(capsys.readouterr().out)
    for name in ("sound_packs", "sound_search"):
        assert report[name]["status"] == "OK"
    assert report["controller_script"]["status"] == "WARN"
    assert not (install.fl_settings_dirs()[0] / "Hardware").exists()
    assert report["warm"] == {"status": "FAIL", "detail": "a session's first calls failed: stretch boom"}

    repo_root = Path(__file__).resolve().parents[2]
    session_ps1 = (repo_root / "scripts" / "windows" / "session-install.ps1").read_text(encoding="utf-8")
    provision_ps1 = (repo_root / "scripts" / "windows" / "provision.ps1").read_text(encoding="utf-8")
    assert "$required = 'controller_script', 'sound_packs', 'sound_search', 'warm'" in session_ps1
    assert session_ps1.index("Start-Process -FilePath $LoopMidiExe") < session_ps1.index("$install = Invoke-Native")
    assert "$prop.Value.status -eq 'FAIL'" in session_ps1
    assert "if ($install.Code -ne 0)" in session_ps1
    assert "Add-Step 'fl_mcp_install' 'failed'" in session_ps1
    assert "if ($sessionFailed) { 'failed' } else { 'ok' }" in provision_ps1


def test_no_midi_section_warns_not_corrupt(reg):
    reg.write_text("<?xml version='1.0'?>\n<XMLReg></XMLReg>", encoding="utf-8")
    before = reg.read_text()
    assert install.configure_midi((26,)).status == "WARN"
    assert reg.read_text() == before  # untouched


def test_cross_key_overreach_regression(reg):
    """CRITICAL regression: an FLMCP Req key with no Port value must NOT cause
    the normalize to reach across </Key> and rewrite another device's port."""
    xml = """<?xml version="1.0"?>
<XMLReg><Key Name="Settings"><Key Name="MIDI">
      <Key Name="MIDI input">
                <Key Name="FLMCP Req">
                  <Value Name="Type" Type="2">-3</Value>
                </Key>
                <Key Name="My Real Keyboard">
                  <Value Name="Port" Type="2">7</Value>
                </Key>
              </Key>
              <Key Name="MIDI output">
              </Key>
</Key></Key></XMLReg>"""
    reg.write_text(xml, encoding="utf-8")
    status = install.configure_midi((26,))
    text = reg.read_text()
    # The unrelated device's port MUST be untouched...
    assert '<Key Name="My Real Keyboard">\n                  <Value Name="Port" Type="2">7</Value>' in text
    # ...and the function must have WARNed rather than silently "succeeded".
    assert status.status == "WARN"


class _FakeRegistry:
    """HKEY_CURRENT_USER as a dict of key path -> REG_SZ values."""

    def __init__(self, keys=(), refuse: str | None = None):
        self.keys: dict[str, dict[str, str]] = {k: {} for k in keys}
        self._refuse = refuse

    def subkeys(self, path):
        prefix = path + "\\"
        return sorted({k[len(prefix):].split("\\")[0] for k in self.keys if k.startswith(prefix)})

    def values(self, path):
        return dict(self.keys.get(path, {}))

    def set_values(self, path, values):
        stored = self.keys.setdefault(path, {})
        stored.update({n: v for n, v in values.items() if n != self._refuse})

    def delete_key(self, path):
        self.keys.pop(path, None)


IL = install.IMAGE_LINE_KEY


# HKCU\Software\Image-Line\FL Studio 26\Devices as FL rewrote it on a clean exit.
_FL_PERSISTED_DEVICES = {
    r"MIDI input\FLMCP Req": {"Type": "-3", "ScriptFolder": "FLMCP Bridge Script", "IDString": "-",
                              "Port": "1", "Enabled": "1", "ConnectionCounter": "4"},
    r"MIDI input\FLMCP Res": {"Type": "0", "ScriptFolder": "", "IDString": "-", "ConnectionCounter": "1",
                              "Port": "-1", "Enabled": "0"},
    r"MIDI output\FLMCP Req": {"Port": "2", "IDString": "-", "Sync": "0", "SendAllNotesOff": "1"},
    r"MIDI output\FLMCP Res": {"Port": "1", "IDString": "-", "Sync": "0", "SendAllNotesOff": "1"},
    r"MIDI output\Microsoft GS Wavetable Synth": {"Port": "-1", "Sync": "0", "SendAllNotesOff": "1", "IDString": "-"},
    r"MIDI output\Microsoft MIDI Mapper": {"Port": "-1", "Sync": "0", "SendAllNotesOff": "1", "IDString": "-"},
}


_MIDI_ON = {"General": {"Enable MIDI output": "1"}, r"General\StepSeqForm": {"AutoSwitchChanFilter": "0"}}


@pytest.mark.parametrize(("key", "value", "ready"), [
    (None, None, True),  # with all that FL adds to these keys by itself
    ("General", None, False),  # FL replies nowhere without the switch
    ("General", {"Enable MIDI output": "0"}, False),
    (r"Devices\MIDI input\FLMCP Req", {"ScriptFolder": "", "Port": "-1"}, False),
    (r"Devices\MIDI output\FLMCP Res", {"Port": "-1"}, False),
])
def test_midi_ready_reads_what_a_running_fl_was_set_up_with(monkeypatch, key, value, ready):
    from fl_mcp.fl import device_plan

    root = rf"{IL}\FL Studio 26"
    reg = _FakeRegistry()
    reg.keys = {rf"{root}\{name}": dict(values) for name, values in _MIDI_ON.items()}
    reg.keys |= {rf"{root}\Devices\{name}": dict(values) for name, values in _FL_PERSISTED_DEVICES.items()}
    if key is not None and value is None:
        del reg.keys[rf"{root}\{key}"]
    elif key is not None:
        reg.keys[rf"{root}\{key}"] |= value
    before = json.dumps(reg.keys)
    monkeypatch.setattr(device_plan.sys, "platform", "win32")
    monkeypatch.setattr(install, "CurrentUserRegistry", lambda: reg)

    assert device_plan.midi_ready(26) is ready
    assert device_plan.midi_ready(25) is None  # that FL has no settings to read
    assert json.dumps(reg.keys) == before


def test_midi_ready_on_a_mac_reads_the_same_facts(reg):
    from fl_mcp.fl import device_plan

    assert device_plan.midi_ready(26) is None  # no file
    reg.write_text(FRESH)
    assert device_plan.midi_ready(26) is False
    assert install.configure_midi((26,)).status == "OK"
    assert device_plan.midi_ready(26) is True
    reg.write_text("not xml")
    assert device_plan.midi_ready(26) is None


@pytest.mark.parametrize(("found", "ready"), [
    (SimpleNamespace(installation=SimpleNamespace(major=25)), 25),  # the FL that runs, whatever else is installed
    (SimpleNamespace(installation=None), None),
    (OSError("closed meanwhile"), None),
])
def test_midi_ready_is_asked_of_the_fl_that_is_open(monkeypatch, found, ready):
    from fl_mcp.fl import device_plan

    def inspect(app):
        if isinstance(found, OSError):
            raise found
        assert app == Path("/the/open/FL")
        return found

    monkeypatch.setattr(device_plan, "running_fl_app", lambda pid: {77: Path("/the/open/FL")}[pid])
    monkeypatch.setattr(device_plan.profile, "inspect_host", inspect)
    monkeypatch.setattr(device_plan, "midi_ready", lambda major: major)
    assert device_plan.open_fl_midi_ready(77) == ready


def test_device_plan_only_targets_verified_host_even_with_newer_preferences():
    from fl_mcp.fl.device_plan import PlanError, _midi_xml, registry_plan

    reg = _FakeRegistry([rf"{IL}\FL Studio 26\General", rf"{IL}\FL Studio 27\General"])
    plan = registry_plan(reg, 26)
    assert plan and all(row["key"].startswith(rf"{IL}\FL Studio 26" + "\\") for row in plan)
    with pytest.raises(PlanError):
        registry_plan(reg, 25)

    newer = '<Key Name="FL Studio 27"/>'
    xml = FRESH.replace('<Key Name="FL Studio 26">', newer + '<Key Name="FL Studio 26">')
    result = _midi_xml(xml.encode(), 26).decode()
    assert newer in result
    assert install._reg_xml_state(result, 26) == "ok"
    with pytest.raises(PlanError):
        _midi_xml(xml.encode(), 25)


def test_windows_device_plan_records_exact_missing_ancestors_without_creating_them():
    from fl_mcp.fl.device_plan import registry_plan

    root = rf"{IL}\FL Studio 26"
    reg = _FakeRegistry([root + r"\General"])
    plans = {row["key"]: row for row in registry_plan(reg, 26)}
    leaf = plans[root + r"\Devices\MIDI input\FLMCP Req"]
    assert not leaf["existed"] and leaf["before"] == {}
    assert leaf["parents"] == [root + r"\Devices\MIDI input", root + r"\Devices"]
    assert leaf["after"]["Enabled"] == "1"
    assert reg.keys == {root + r"\General": {}}
    with pytest.raises(OSError, match="Start FL"):
        registry_plan(_FakeRegistry(), 26)


def test_windows_device_plan_preserves_unknown_settings_and_active_devices():
    from fl_mcp.fl.device_plan import registry_plan

    root = rf"{IL}\FL Studio 26"
    reg = _FakeRegistry()
    general = root + r"\General\StepSeqForm"
    device = root + r"\Devices\MIDI output\My Keyboard"
    reg.keys[general] = {"AutoSwitchChanFilter": "1", "Other": "unchanged"}
    reg.keys[device] = {"Port": "4"}
    for sub, values in _FL_PERSISTED_DEVICES.items():
        reg.keys[rf"{root}\Devices\{sub}"] = dict(values)
    snapshot = json.dumps(reg.keys)
    plans = {row["key"]: row for row in registry_plan(reg, 26)}
    assert device not in plans
    assert plans[general]["before"] == {"AutoSwitchChanFilter": "1"}
    stale = plans[root + r"\Devices\MIDI input\FLMCP Res"]
    assert stale["before"] and stale["after"] is None and stale["existed"] and not stale["parents"]
    assert json.dumps(reg.keys) == snapshot


def test_windows_assignment_survives_the_devices_fl_remembers():
    """Live, 26.2.3 and 26.1.6, 2026-12-26: with the switch missing, the reply
    port as an input or a Microsoft output without a port each left the controller
    silent on every start. With it on, FL's own rewrite linked after kills and
    clean exits, so the outputs FL remembers stay as they are."""
    reg = _FakeRegistry([rf"{IL}\FL Studio 21\General", rf"{IL}\FL Studio 26\General", rf"{IL}\Shared\Paths"])
    for sub, values in _FL_PERSISTED_DEVICES.items():
        reg.keys[rf"{IL}\FL Studio 26\Devices\{sub}"] = dict(values)
    step = install.configure_midi_registry(reg, (26,))
    assert step.status == "OK" and "FL Studio 26" in step.detail
    prefix = rf"{IL}\FL Studio 26\Devices" + "\\"
    assert {k[len(prefix):]: v for k, v in reg.keys.items() if k.startswith(prefix)} == {
        r"MIDI input\FLMCP Req": {"Type": "-3", "ScriptFolder": "FLMCP Bridge Script", "IDString": "-",
                                  "Port": "1", "Enabled": "1"},
        r"MIDI output\FLMCP Res": {"Port": "1", "IDString": "-"},
        # Parked off the control port, or FL links it to the script and the replies loop back.
        r"MIDI output\FLMCP Req": {"Port": "2", "IDString": "-"},
        **{name: values for name, values in _FL_PERSISTED_DEVICES.items() if "Microsoft" in name},
    }
    assert reg.values(rf"{IL}\FL Studio 26\General") == {"Enable MIDI output": "1"}
    assert not any("FL Studio 21\\Devices" in k for k in reg.keys)


def test_windows_assignment_keeps_a_device_someone_assigned():
    """Only what FL merely remembers goes: a real output with a port, and any
    input, stay as their owner set them."""
    keyboard_in = rf"{IL}\FL Studio 26\Devices\MIDI input\My Keyboard"
    synth_out = rf"{IL}\FL Studio 26\Devices\MIDI output\My Synth"
    reg = _FakeRegistry([rf"{IL}\FL Studio 26\General"])
    reg.keys[keyboard_in] = {"Type": "0", "Port": "-1", "Enabled": "1"}
    reg.keys[synth_out] = {"Port": "3", "IDString": "-"}
    assert install.configure_midi_registry(reg, (26,)).status == "OK"
    assert reg.values(keyboard_in) == {"Type": "0", "Port": "-1", "Enabled": "1"}
    assert reg.values(synth_out) == {"Port": "3", "IDString": "-"}


def test_windows_turns_on_the_reply_switch_fl_wrote_as_off():
    from fl_mcp.fl.device_plan import registry_plan

    general = rf"{IL}\FL Studio 26\General"
    reg = _FakeRegistry()
    reg.keys[general] = {"Enable MIDI output": "0", "Run counter": "3"}
    row = next(row for row in registry_plan(reg, 26) if row["key"] == general)
    assert (row["before"], row["after"]) == ({"Enable MIDI output": "0"}, {"Enable MIDI output": "1"})
    assert install.configure_midi_registry(reg, (26,)).status == "OK"
    assert reg.values(general) == {"Enable MIDI output": "1", "Run counter": "3"}


def test_windows_assignment_warns_when_fl_never_ran_for_this_user():
    assert install.configure_midi_registry(_FakeRegistry([rf"{IL}\Shared\Paths"]), (26,)).status == "WARN"


def test_windows_sets_the_fl_options_and_keeps_the_rest_of_their_key():
    step_seq = rf"{IL}\FL Studio 26\General\StepSeqForm"
    reg = _FakeRegistry([rf"{IL}\FL Studio 26\General"])
    reg.keys[step_seq] = {"AutoSwitchChanFilter": "1", "Width": "800"}
    assert install.configure_midi_registry(reg, (26,)).status == "OK"
    assert reg.values(step_seq) == {"AutoSwitchChanFilter": "0", "Width": "800"}
    assert install.configure_midi_registry(_FakeRegistry([rf"{IL}\FL Studio 26\General"],
                                                         refuse="AutoSwitchChanFilter"), (26,)).status == "FAIL"


def test_windows_assignment_fails_on_a_read_back_mismatch():
    reg = _FakeRegistry([rf"{IL}\FL Studio 26\General"], refuse="Enabled")
    assert install.configure_midi_registry(reg, (26,)).status == "FAIL"


def test_fl_settings_reads_a_section_of_the_asked_versions_key():
    # FL keeps the questions it was told not to ask again under RMC (live: PopupRec=1).
    reg = _FakeRegistry([f"{IL}\\FL Studio 25\\RMC", f"{IL}\\FL Studio 26\\RMC"])
    reg.keys[f"{IL}\\FL Studio 26\\RMC"] = {"PopupRec": "1"}

    assert install.fl_settings("RMC", 26, reg) == {"PopupRec": "1"}
    assert install.fl_settings("RMC", 25, reg) == {}


def test_macos_reads_only_the_asked_versions_record_prompt_setting_without_changing_it(reg):
    with pytest.raises(OSError):  # no reg.xml: unknown, not "no setting"
        install.fl_settings("RMC", 26)
    reg.write_text("<XMLReg>")
    with pytest.raises(install.ET.ParseError):
        install.fl_settings("RMC", 26)
    saved = '<Key Name="RMC"><Value Name="PopupRec" Type="2">1</Value></Key>'
    version = '<Key Name="FL Studio 26">'
    template = FRESH.replace(version, '<Key Name="FL Studio 21">' + saved + '</Key>' + version)
    reg.write_text(template)
    assert install.fl_settings("RMC", 26) == {}
    assert install.fl_settings("RMC", 21) == {"PopupRec": "1"}
    current = template.replace(version, version + saved)
    reg.write_text(current)
    assert install.fl_settings("RMC", 26) == {"PopupRec": "1"}
    assert reg.read_text() == current


def test_windows_user_install_skips_bridge_and_clients(setup_host, tmp_path, monkeypatch, capsys):
    _fake_fl(tmp_path, monkeypatch)
    monkeypatch.setattr(install.sys, "platform", "win32")
    registry = _FakeRegistry([rf"{IL}\FL Studio 26\General"])
    monkeypatch.setattr(install, "CurrentUserRegistry", lambda: registry)
    monkeypatch.setattr(install, "check_midi_ports", lambda: install.InstallStep(status="OK", detail="open"))
    monkeypatch.setattr(install.bridge, "install_hosts", lambda *args: pytest.fail("touched Program Files"))
    monkeypatch.setattr(install, "install_mcp_clients", lambda: pytest.fail("changed clients"))
    install.main(["--no-clients", "--no-bridge", "--json"])
    steps = json.loads(capsys.readouterr().out)
    assert "mcp_clients" not in steps and "bridge" not in steps
    for name in ("controller_script", "midi_assignment", "midi_ports"):
        assert steps[name]["status"] == "OK"
    assert registry.values(rf"{IL}\FL Studio 26\Devices\MIDI input\FLMCP Req")["Enabled"] == "1"


@pytest.mark.parametrize(("content", "status", "left"), [
    (b"ours", "OK", False),
    (b"ours, then edited", "WARN", True),
    (None, "OK", False),
])
def test_setup_removes_only_the_retired_script_it_installed(tmp_path, monkeypatch, content, status, left):
    scripts = tmp_path / "Piano roll scripts"
    scripts.mkdir()
    (scripts / "Mine.pyscript").write_bytes(b"ours")
    retired = scripts / install.RETIRED_SCRIPT
    if content is not None:
        retired.write_bytes(content)
    monkeypatch.setattr(install, "piano_roll_scripts_dir", lambda: scripts)
    monkeypatch.setattr(install, "RETIRED_SCRIPT_SHA256", hashlib.sha256(b"ours").hexdigest())
    assert install.remove_retired_script().status == status
    assert retired.exists() is left
    assert (scripts / "Mine.pyscript").read_bytes() == b"ours"
