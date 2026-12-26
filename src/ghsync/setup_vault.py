"""The init command: puts the spreadsheet, the charts and the Health note into a vault. Never overwrites a file."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import config_file
from .errors import ConfigError
from .sheet import DAILY, DAILY_COLUMNS, WORKOUT_COLUMNS, WORKOUTS, dump


@dataclass
class InitResult:
    created: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)


def local_timezone() -> str:
    """This computer's IANA zone name, from the /etc/localtime link that macOS and Linux both use."""
    name = os.path.realpath("/etc/localtime").partition("zoneinfo/")[2]
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("Could not tell this computer's time zone.",
                          hint="Add it, for example: --timezone Europe/London") from None
    return name


def _templates(node, prefix: str = ""):
    for item in sorted(node.iterdir(), key=lambda i: i.name):
        if item.is_dir():
            yield from _templates(item, f"{prefix}{item.name}/")
        elif item.name.endswith((".md", ".js", ".css", ".py")):
            yield prefix + item.name, item.read_text("utf-8")


def init_vault(vault: Path, *, folder: str = "Health", timezone: str | None = None) -> InitResult:
    vault = vault.expanduser().resolve()
    if not vault.is_dir():
        raise ConfigError("The vault folder was not found.", hint="Give the path of an existing Obsidian vault.")
    relative = PurePosixPath(folder)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts or set(folder) & set('"\\`\n'):
        raise ConfigError("--folder must be a plain folder name inside the vault.")
    root = vault / relative
    if not root.resolve().is_relative_to(vault):
        raise ConfigError("--folder leads outside the vault.")
    tz = timezone or local_timezone()
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"Unknown time zone: {tz}") from None

    content = {name: text.replace("__FOLDER__", str(relative)).replace("__TIMEZONE__", tz)
               for name, text in _templates(files("ghsync") / "vault_template")}
    content[f"System/{DAILY}"] = dump(DAILY_COLUMNS, []).decode()
    content[f"System/{WORKOUTS}"] = dump(WORKOUT_COLUMNS, []).decode()
    result = InitResult()

    def create(path: Path, text: str, label: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(text)
        except FileExistsError:
            result.kept.append(label)
        else:
            result.created.append(label)

    for name, text in content.items():
        create(root / name, text, f"{relative}/{name}")
    (root / "Medical Records").mkdir(exist_ok=True)
    # JSON strings are valid TOML strings.
    settings = {"vault_path": str(vault), "output": "spreadsheet", "sheet_dir": f"{relative}/System", "timezone": tz}
    create(config_file(), "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in settings.items()),
           str(config_file()))
    return result
