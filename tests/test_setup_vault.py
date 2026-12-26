"""The init command on a throwaway vault."""
from __future__ import annotations

import json

import pytest

from ghsync import cli
from ghsync.config import load_config
from ghsync.errors import ConfigError
from ghsync.setup_vault import init_vault, local_timezone


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("GHSYNC_CONFIG", str(tmp_path / "state" / "config.toml"))
    (tmp_path / "vault").mkdir()
    return tmp_path / "vault"


def test_init_creates_a_working_setup(vault):
    result = init_vault(vault, folder="My Health", timezone="Europe/London")
    assert not result.kept
    config = load_config()
    assert (config.vault_path, config.spreadsheet, config.sheet_dir, config.timezone) \
        == (vault.resolve(), True, "My Health/System", "Europe/London")
    folder = vault / "My Health"
    assert json.loads((folder / "System/daily.json").read_text())["rows"] == []
    for path in folder.rglob("*"):
        if path.is_file():
            assert "__" not in path.read_text().replace("__name__", "").replace("__main__", "") \
                .replace("__file__", "").replace("__doc__", "").replace("__init__", "").replace("__healthViews", ""), path.name
    assert 'dv.view("My Health/System/health-view"' in (folder / "Charts.md").read_text()
    compile((folder / "System/update_health.py").read_text(), "update_health.py", "exec")


def test_the_new_spreadsheet_can_be_written(vault):
    from datetime import date, datetime

    from ghsync.engine import make_writer
    from ghsync.sheet import SheetDay
    init_vault(vault, timezone="Europe/London")
    config = load_config()
    writer = make_writer(config, lambda: datetime(2031, 3, 20, 12, tzinfo=config.tz))
    assert writer.write(SheetDay(date(2031, 3, 14), cells={"steps_fitbit": 1234})).status == "created"
    assert writer.row(date(2031, 3, 14))["steps"] == 1234


def test_init_never_overwrites(vault):
    (vault / "Health").mkdir()
    (vault / "Health/Health.md").write_text("mine")
    result = init_vault(vault, timezone="UTC")
    assert (vault / "Health/Health.md").read_text() == "mine" and result.kept == ["Health/Health.md"]
    assert init_vault(vault, timezone="UTC").created == []


@pytest.mark.parametrize("folder", ["../out", "/abs", "", 'a"b'])
def test_bad_folders_are_refused(vault, folder):
    with pytest.raises(ConfigError):
        init_vault(vault, folder=folder, timezone="UTC")
    assert list(vault.iterdir()) == []


def test_command(vault, capsys):
    assert cli.main(["init", str(vault), "--timezone", "UTC"]) == 0
    assert "Health/System/daily.json" in capsys.readouterr().out
    assert cli.main(["init", str(vault / "missing")]) == 2
    assert local_timezone()
