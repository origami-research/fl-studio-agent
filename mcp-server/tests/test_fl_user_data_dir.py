"""FL's user data folder follows reg.xml, with the default when it is missing."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from fl_mcp.core.carriers.spool import SpoolCarrier, SpoolUnavailable, spool_roots
from fl_mcp.fl import paths
from fl_mcp.schemas import SpoolCommand


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("FLMCP_SPOOL_ROOT", raising=False)
    return tmp_path


def _reg(home: Path, body: str) -> None:
    reg = home / "Library" / "Preferences" / "Image-Line" / "reg.xml"
    reg.parent.mkdir(parents=True)
    reg.write_text(f'<?xml version="1.0"?>\n<Root>{body}</Root>\n', encoding="utf-8")


def test_custom_user_data_folder_from_reg_xml(home):
    custom = home / "Documents" / "Music" / "Image-Line"
    (custom / "FL Studio" / "Settings").mkdir(parents=True)
    (home / "Documents" / "Image-Line" / "FL Studio" / "Settings").mkdir(parents=True)  # stale default
    _reg(home, f'<Value Name="Other" Type="2">/nope/</Value><Value Name="Shared data" Type="2">{custom}/</Value>')

    assert paths.fl_user_data_dir() == custom
    assert paths.fl_settings_dirs() == [custom / "FL Studio" / "Settings"]
    assert spool_roots()[0] == custom / "FL Studio" / "Settings" / "Piano roll scripts" / "FLMCP"


def test_missing_reg_xml_falls_back_to_documents(home):
    assert paths.fl_user_data_dir() == home / "Documents" / "Image-Line"


def test_missing_value_falls_back_to_documents(home):
    _reg(home, '<Value Name="Other" Type="2">/nope/</Value>')
    assert paths.fl_user_data_dir() == home / "Documents" / "Image-Line"


def test_unavailable_error_names_the_resolved_folder(home):
    custom = home / "Music" / "Image-Line"
    _reg(home, f'<Value Name="Shared data" Type="2">{custom}/</Value>')
    carrier = SpoolCarrier()
    with pytest.raises(SpoolUnavailable, match=re.escape(str(custom))):
        carrier.send(SpoolCommand(id=1, op="ping", args={}))
