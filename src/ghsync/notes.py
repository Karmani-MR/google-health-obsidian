"""Merge one HealthDay into one Obsidian daily note without disturbing anything else in it.

The frontmatter is edited as text: PyYAML's token positions say where each machine-owned value starts
and ends, and only those spans are replaced. The result is parsed again and compared with the original
before anything is written. Error messages never contain note content or health values.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .errors import ConfigError, NoteConflictError, NoteError, VaultUnavailableError
from .models import (
    FIELD_GROUPS,
    FIELD_TO_DATA_TYPE,
    FIELD_TO_GROUP,
    MACHINE_FIELDS,
    METRIC_FIELDS,
    SOURCE,
    HealthDay,
    NoteResult,
)

_BOM = "\ufeff"
_FENCE = re.compile(r"---[ \t]*\r?")
_ISO_DATETIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)")
# Characters YAML treats as line breaks or as unprintable; json.dumps leaves these alone.
_YAML_UNSAFE = re.compile("[\x7f-\x9f\u2028\u2029\ud800-\udfff\ufeff\ufffe\uffff]")
# Exactly what _temp_file creates. Obsidian ignores names that start with a dot.
_TEMP_NAME = re.compile(r"\.ghsync-.+\.md-[0-9a-f]{12}\.tmp", re.S)
_MACHINE = frozenset(MACHINE_FIELDS)

# Dataview inline queries read the frontmatter live, so this text never needs rewriting.
_BODY = """\
# Health — {day}

- **Activity:** `= default(this.steps, "–")` steps · `= default(this.distance_km, "–")` km · \
`= default(this.flights_climbed, "–")` floors · `= default(this.active_minutes, "–")` active min
- **Exercise:** `= join(ldefault(this.exercise_sessions, "–"), "; ")`
- **Sleep:** `= default(this.sleep_hours, "–")` h · \
`= default(dateformat(this.sleep_start, "HH:mm"), "–")` to \
`= default(dateformat(this.sleep_end, "HH:mm"), "–")` · deep `= default(this.sleep_deep_min, "–")` / \
REM `= default(this.sleep_rem_min, "–")` / light `= default(this.sleep_light_min, "–")` min
- **Body:** `= default(this.weight_lb, "–")` lb · `= default(this.body_fat_pct, "–")` % fat
- **Vitals:** resting `= default(this.resting_hr, "–")` bpm · HRV `= default(this.hrv_ms, "–")` ms · \
SpO2 `= default(this.spo2_pct, "–")` % · `= default(this.respiratory_rate, "–")` breaths/min
- **Nutrition:** `= default(this.calories_in, "–")` kcal in · \
`= default(this.calories_out_total, "–")` kcal out · protein `= default(this.protein_g, "–")` g · \
carbs `= default(this.carbs_g, "–")` g · fat `= default(this.fat_g, "–")` g · \
water `= default(this.water_ml, "–")` ml

## Notes

"""


# --- YAML values ---------------------------------------------------------------------------------

def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _same(existing: Any, new: Any) -> bool:
    """Equal in value and in type, so that '5000' (text) is corrected to 5000 but 5.0 is left alone."""
    if _is_empty(existing) or _is_empty(new):
        return _is_empty(existing) and _is_empty(new)
    if isinstance(existing, bool):
        return False
    if isinstance(new, (int, float)):
        return isinstance(existing, (int, float)) and existing == new
    if isinstance(new, str) and isinstance(existing, datetime):
        try:
            return datetime.fromisoformat(new).isoformat() == existing.isoformat()
        except ValueError:
            return False
    return type(existing) is type(new) and existing == new


def _quote(text: str) -> str:
    return _YAML_UNSAFE.sub(lambda m: f"\\u{ord(m[0]):04x}", json.dumps(text, ensure_ascii=False))


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        raise NoteError("A metric has an unsupported value type (bool).")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise NoteError("A metric is not a finite number.")
        text = repr(value)
        return format(Decimal(text), "f") if "e" in text else text
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        plain = value == SOURCE or _ISO_DATETIME.fullmatch(value)
        return value if plain else _quote(value)
    raise NoteError(f"A metric has an unsupported value type ({type(value).__name__}).")


def _render_value(key: str, value: Any, nl: str, indent: str) -> str:
    """Text that follows `key:`."""
    if _is_empty(value):
        return ""
    if key in ("estimated_fields", "retained_fields"):
        return f" [{', '.join(value)}]"
    if isinstance(value, list):
        return "".join(f"{nl}{indent}  - {_scalar(item)}" for item in value)
    return " " + _scalar(value)


# --- Frontmatter as text --------------------------------------------------------------------------

def _yaml_error(exc: Exception) -> NoteError:
    # Only the kind of problem and its position: PyYAML's own message quotes the note.
    mark = getattr(exc, "problem_mark", None)
    where = f" near line {mark.line + 2}" if mark is not None else ""
    return NoteError(f"The note's frontmatter is not valid YAML ({type(exc).__name__}{where}).",
                     hint="Fix the frontmatter in Obsidian; the note was not changed.")


def _check_duplicates(root: yaml.Node | None) -> None:
    stack, seen = [root], set()
    while stack:
        node = stack.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            keys = [(k.tag, k.value) for k, _ in node.value if isinstance(k, yaml.ScalarNode)]
            if len(keys) != len(set(keys)):
                raise NoteError("The note's frontmatter has a duplicate key.",
                                hint="Remove the duplicate in Obsidian; the note was not changed.")
            stack.extend(n for pair in node.value for n in pair)


def _load(text: str) -> dict:
    try:
        loader = yaml.SafeLoader(text)
        try:
            root = loader.get_single_node()
            _check_duplicates(root)
            data = {} if root is None else loader.construct_document(root)
        finally:
            loader.dispose()
    except NoteError:
        raise
    except Exception as exc:  # PyYAML also leaks ValueError, TypeError, RecursionError...
        raise _yaml_error(exc) from None
    if not isinstance(data, dict):
        raise NoteError("The note's frontmatter is not a set of `key: value` lines.")
    return data


@dataclass
class _Entry:
    """One top-level `key: value`. Offsets are into the frontmatter text."""
    start: int
    key: str | None = None
    colon: int | None = None    # just after the colon
    end: int = 0                # end of the value (== colon when empty)


@dataclass
class _Layout:
    entries: list[_Entry]
    comments: list[tuple[int, str]]
    indent: str


_OPEN = (yaml.BlockMappingStartToken, yaml.BlockSequenceStartToken,
         yaml.FlowMappingStartToken, yaml.FlowSequenceStartToken)
_CLOSE = (yaml.BlockEndToken, yaml.FlowMappingEndToken, yaml.FlowSequenceEndToken)
_NOT_CONTENT = (yaml.KeyToken, yaml.BlockEndToken, yaml.BlockMappingStartToken,
                yaml.BlockSequenceStartToken, yaml.StreamEndToken, yaml.DocumentEndToken)


def _layout(text: str) -> _Layout:
    try:
        tokens = list(yaml.scan(text, Loader=yaml.SafeLoader))
    except Exception as exc:
        raise _yaml_error(exc) from None
    entries: list[_Entry] = []
    comments: list[tuple[int, str]] = []
    depth, position, indent = 0, 0, ""
    for token in tokens:
        start, stop = token.start_mark.index, token.end_mark.index
        # Between two tokens there is only whitespace and comments.
        for m in re.finditer(r"#[^\r\n]*", text[position:start]):
            comments.append((position + m.start(), m[0]))
        position = max(position, stop)
        if isinstance(token, yaml.ScalarToken) and token.style in ("|", ">"):
            m = re.match(r"[^\r\n#]*[ \t](#[^\r\n]*)", text[start:])
            if m:
                comments.append((start + m.start(1), m[1]))

        if isinstance(token, _CLOSE):
            depth -= 1
        if depth == 0 and isinstance(token, yaml.FlowMappingStartToken):
            raise NoteError("The note's frontmatter is one inline {...} mapping, which cannot be merged.",
                            hint="Use one `key: value` per line.")
        if depth == 0 and isinstance(token, yaml.BlockMappingStartToken):
            indent = " " * token.start_mark.column
        if depth == 1:
            entry = entries[-1] if entries else None
            if isinstance(token, yaml.KeyToken):
                entries.append(_Entry(start, end=stop))
                continue
            if entry and entry.colon is None:
                if isinstance(token, yaml.ValueToken):
                    entry.colon = entry.end = stop
                    continue
                if isinstance(token, yaml.ScalarToken) and entry.key is None:
                    entry.key = token.value
                    entry.end = stop
                    continue
        if entries and entries[-1].colon is not None and not isinstance(token, _NOT_CONTENT):
            entries[-1].end = stop
        if isinstance(token, _OPEN):
            depth += 1
    for entry in entries:  # block scalars end after their line break
        if entry.colon is not None:
            entry.end = entry.colon + len(text[entry.colon:entry.end].rstrip())
    return _Layout(entries, comments, indent)


def _split(text: str) -> tuple[str, str, str] | None:
    """(opening line, frontmatter, closing line + body), or None when the note has no frontmatter."""
    if re.match(r"---[ \t]*\r(?!\n)", text):
        raise NoteError("The note uses old Mac (CR only) line endings, which cannot be merged.")
    first, newline, _ = text.partition("\n")
    if not _FENCE.fullmatch(first):
        return None
    begin = position = len(first) + 1
    while newline and position < len(text):
        end = text.find("\n", position)
        end = len(text) if end < 0 else end
        if _FENCE.fullmatch(text[position:end]):
            return text[:begin], text[begin:position], text[position:]
        position = end + 1
    raise NoteError("The note starts with `---` but the frontmatter is never closed.",
                    hint="Add the closing `---`; the note was not changed.")


def _apply(front: str, changes: dict[str, Any], nl: str) -> str:
    """Replace or insert the given machine keys; everything else is copied through."""
    layout = _layout(front)
    machine = {e.key: e for e in layout.entries if e.key in _MACHINE}
    edits: list[tuple[int, int, str]] = []
    for key, entry in machine.items():
        if key not in changes:
            continue
        if entry.colon is None:
            raise NoteError(f"The frontmatter key `{key}` has an unsupported form.")
        value, end = _render_value(key, changes[key], nl, layout.indent), entry.end
        if any(entry.colon <= at < end for at, _ in layout.comments):
            # Comments inside a replaced multi-line value move to their own lines below it.
            line_end = re.compile(r"\r?\n|\Z").search(front, end).start()
            value += "".join(f"{nl}{layout.indent}{c}" for at, c in layout.comments
                             if entry.colon <= at < line_end)
            end = line_end
        edits.append((entry.colon, end, value))

    missing = [k for k in MACHINE_FIELDS if k in changes and k not in machine]
    if missing:
        at = len(front)
        if machine:
            newline = front.find("\n", max(e.end for e in machine.values()))
            at = len(front) if newline < 0 else newline + 1
        edits.append((at, at, "".join(
            f"{layout.indent}{k}:{_render_value(k, changes[k], nl, layout.indent)}{nl}" for k in missing)))
    for start, end, value in sorted(edits, reverse=True):
        front = front[:start] + value + front[end:]
    return front


def _verify(old_front: str, new_front: str, changes: dict[str, Any]) -> None:
    """Prove that only the intended machine values differ."""
    old, new = _load(old_front), _load(new_front)

    def foreign(front: str, data: dict) -> tuple:
        layout = _layout(front)
        return (
            repr([(k, v) for k, v in data.items() if k not in _MACHINE]),
            [front[e.start:e.end] for e in layout.entries if e.key not in _MACHINE],
            [c for _, c in layout.comments],
        )

    intact = foreign(old_front, old) == foreign(new_front, new)
    for key in MACHINE_FIELDS:
        if key in changes:
            intact = intact and key in new and _same(new[key], changes[key])
        else:
            intact = intact and repr(old.get(key)) == repr(new.get(key))
    if not intact:
        raise NoteError("Merging would have altered other parts of the note, so nothing was written.")


# --- Merge rule -----------------------------------------------------------------------------------

def _names(value: Any) -> set[str]:
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return {i for i in items if isinstance(i, str)} & set(METRIC_FIELDS)


def _merge(old: dict, day: HealthDay, *, new_note: bool) -> tuple[dict[str, Any], bool]:
    """Machine keys to change, and whether a value written by ghsync earlier is being cleared."""
    unknown = day.unknown_fields
    was_retained, was_estimated = _names(old.get("retained_fields")), _names(old.get("estimated_fields"))
    want: dict[str, Any] = {"date": day.day, "source": SOURCE}
    retained, estimated, from_google, clears = [], [], set(), False

    recorded = old.get("date")
    if not _is_empty(recorded):
        if isinstance(recorded, datetime):
            recorded = recorded.date()
        if str(recorded) != day.day.isoformat():
            raise NoteError("The `date` in the frontmatter does not match the date in the file name.",
                            hint="Correct whichever is wrong; the note was not changed.")
        del want["date"]

    for field in METRIC_FIELDS:
        group, value = FIELD_TO_GROUP[field], day.values[field]
        filled = not _is_empty(old.get(field))
        ours = old.get(f"source_{group}") == SOURCE and field not in was_retained
        if field in unknown:
            # Left alone, but a value that is not ours is recorded as such now, or a later run
            # that finds other data for the group would mistake it for ours and clear it.
            if filled and not ours:
                retained.append(field)
            elif filled:
                from_google.add(group)
                if field in was_estimated:
                    estimated.append(field)
            if new_note:
                want[field] = None
        elif not _is_empty(value):
            want[field] = value
            from_google.add(group)
            if field in day.estimated:
                estimated.append(field)
        elif filled and not ours:
            retained.append(field)
        else:
            want[field] = None
            clears = clears or filled

    for group, fields in FIELD_GROUPS.items():
        key = f"source_{group}"
        if group in from_google:
            want[key] = SOURCE
        elif new_note or (not unknown.issuperset(fields) and old.get(key) in (None, "", SOURCE)):
            want[key] = None    # someone else's provenance label stays with the values it describes
    want["estimated_fields"], want["retained_fields"] = estimated, retained
    return {k: v for k, v in want.items() if k not in old or not _same(old[k], v)}, clears


# --- Writer ---------------------------------------------------------------------------------------

@dataclass
class _Draft:
    result: NoteResult
    target: Path
    before: bytes | None    # None = the note does not exist
    after: bytes
    backup: bool = False


def _lines(text: str) -> list[str]:
    parts = text.split("\n")    # str.splitlines would also split on form feeds, U+2028...
    return [p + "\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _diff(path: str, before: str | None, after: str) -> str:
    # The trailing tab is how diff marks the end of a file name that contains spaces.
    out = difflib.unified_diff(_lines(before or ""), _lines(after),
                               "/dev/null" if before is None else f"a/{path}\t", f"b/{path}\t")
    return "".join(x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in out)


class NoteWriter:
    def __init__(self, vault: Path, daily_dir: str, *,
                 now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
                 backup_dir: Path | None = None):
        relative = PurePosixPath(daily_dir)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ConfigError("daily_dir must be a relative path inside the vault")
        self.vault = Path(vault)
        self.daily = relative
        self.now = now
        self.backup_dir = Path(backup_dir) if backup_dir is not None else None

    def check_vault(self) -> None:
        top = self.daily.parts[0]
        try:
            if not self.vault.is_dir():
                raise VaultUnavailableError("The vault folder was not found.")
            if not (self.vault / top).is_dir():
                raise VaultUnavailableError(f"The vault has no `{top}` folder.")
            daily = self.vault / self.daily
            if not daily.resolve().is_relative_to(self.vault.resolve()):
                raise VaultUnavailableError(f"`{self.daily}` is a link that leads outside the vault.")
            if daily.exists() and not daily.is_dir():
                raise VaultUnavailableError(f"`{self.daily}` is not a folder.")
        except (OSError, RuntimeError) as exc:
            raise VaultUnavailableError(f"The vault cannot be read ({type(exc).__name__}).") from None

    def plan(self, day: HealthDay) -> NoteResult:
        return self._draft(day).result

    def write(self, day: HealthDay) -> NoteResult:
        draft = self._draft(day)
        for folder in {self.vault / self.daily, draft.target.parent, self.backup_dir} - {None}:
            self._remove_leftovers(folder)
        result = draft.result
        if result.status == "unchanged":
            return result
        try:
            if draft.backup:
                self._back_up(day.day, draft.before)
            folder = self.vault / self.daily.parts[0]
            for part in self.daily.parts[1:]:
                folder = folder / part
                folder.mkdir(exist_ok=True)
            self._replace(draft)
        except OSError as exc:
            raise VaultUnavailableError(f"The note could not be written ({type(exc).__name__}).") from None
        result.status = {"would_create": "created", "would_update": "updated"}[result.status]
        return result

    # -- internals

    def _locate(self, day: date) -> tuple[Path, bytes | None]:
        self.check_vault()
        path = self.vault / self.daily / f"{day.isoformat()}.md"
        try:
            target = path.resolve()
            if not target.is_relative_to(self.vault.resolve()):
                raise NoteError("The note is a link that leads outside the vault.")
            if path.is_symlink() and not target.exists():
                raise NoteError("The note is a broken link.")
            if (path.parent / f".{path.name}.icloud").exists():
                raise NoteError("The note is still in iCloud and not downloaded to this computer.",
                                hint="Open the note once so iCloud downloads it.")
            if not target.exists():
                return target, None
            if not target.is_file():
                raise NoteError("The note's path is not a regular file.")
            return target, target.read_bytes()
        except (OSError, RuntimeError) as exc:
            raise NoteError(f"The note could not be read ({type(exc).__name__}).") from None

    def _draft(self, day: HealthDay) -> _Draft:
        target, before = self._locate(day.day)
        path = str(self.daily / f"{day.day.isoformat()}.md")
        if set(FIELD_TO_DATA_TYPE.values()) <= set(day.failed):   # nothing was read: nothing to say
            return _Draft(NoteResult(day.day, path, "unchanged"), target, before, before or b"")
        try:
            original = (before or b"").decode("utf-8")
        except UnicodeDecodeError:
            raise NoteError("The note is not valid UTF-8 text.") from None

        bom = _BOM if original.startswith(_BOM) else ""
        text = original[len(bom):]
        new_note = not text
        parts = None if new_note else _split(text)
        if parts:
            opening, front, rest = parts
            nl = "\r\n" if opening.endswith("\r\n") else "\n"
        else:
            newline = re.search(r"\r?\n", text)
            nl = newline[0] if newline else "\n"
            body = _BODY.format(day=day.day.isoformat()) if new_note else text
            opening, front, rest = f"---{nl}", "", f"---{nl}{body}"

        old = _load(front)
        changes, clears = _merge(old, day, new_note=new_note)
        if not changes and not _is_empty(old.get("synced_at")):
            return _Draft(NoteResult(day.day, path, "unchanged"), target, before, before or b"")
        now = self.now()
        if now.tzinfo is None:
            raise ValueError("now() must return an aware datetime")
        changes["synced_at"] = now.isoformat(timespec="seconds")

        new_front = _apply(front, changes, nl)
        _verify(front, new_front, changes)
        merged = opening + new_front + rest
        if _split(merged) != (opening, new_front, rest):
            raise NoteError("Merging would have altered the note's body, so nothing was written.")

        # ghsync's own marks mean the original was backed up already, or that ghsync created the note.
        handled = old.get("source") == SOURCE and not _is_empty(old.get("synced_at"))
        after = bom + merged
        return _Draft(
            NoteResult(day.day, path, "would_create" if before is None else "would_update",
                       _diff(path, None if before is None else original, after)),
            target, before, after.encode("utf-8"), backup=bool(before) and (clears or not handled))

    def _back_up(self, day: date, content: bytes) -> None:
        if self.backup_dir is None:
            return
        self.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        copy = self.backup_dir / f"{day.isoformat()}.{hashlib.sha256(content).hexdigest()[:12]}.md"
        if copy.exists() and copy.read_bytes() == content:
            return
        temp = self._temp_file(copy, content, 0o600)
        try:
            os.replace(temp, copy)
        finally:
            temp.unlink(missing_ok=True)

    @staticmethod
    def _remove_leftovers(folder: Path) -> None:
        """Delete temp files of a run that was killed. Callers hold the run lock, so none are in use."""
        try:
            for entry in list(os.scandir(folder)):
                if _TEMP_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    os.unlink(entry.path)
        except OSError:
            pass    # no such folder yet, or read-only; writing reports that itself

    @staticmethod
    def _temp_file(target: Path, content: bytes, mode: int) -> Path:
        temp = target.parent / f".ghsync-{target.name}-{secrets.token_hex(6)}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return temp

    def _replace(self, draft: _Draft) -> None:
        target = draft.target
        if draft.before is not None and target.exists() and not os.access(target, os.W_OK):
            raise NoteError("The note is read-only.")
        temp = self._temp_file(target, draft.after, 0o666 if draft.before is None else 0o600)
        try:
            if draft.before is None:
                self._publish_new(temp, target)
            else:
                try:
                    shutil.copystat(target, temp)   # mode, and extended attributes on Linux
                    os.utime(temp)                  # but a current time, so Obsidian notices the change
                    current = target.read_bytes()
                except FileNotFoundError:
                    current = None
                if current != draft.before:
                    raise NoteConflictError("The note changed while it was being merged.",
                                            hint="It was left as it is and will be retried.")
                os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
        try:
            fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass    # not supported on every filesystem; the note itself is already synced

    @staticmethod
    def _publish_new(temp: Path, target: Path) -> None:
        conflict = NoteConflictError("The note was created by something else at the same moment.",
                                     hint="It was left as it is and will be merged on the next run.")
        try:
            os.link(temp, target)       # atomic, and fails rather than overwrite
        except FileExistsError:
            raise conflict from None
        except OSError:                 # filesystem without hard links
            if target.exists():
                raise conflict from None
            os.replace(temp, target)


# --- Plain-text summary -----------------------------------------------------------------------------

_LABELS = {
    "steps": "steps", "distance_km": "km", "flights_climbed": "floors", "active_minutes": "active min",
    "active_zone_minutes": "zone min", "calories_out_total": "kcal total", "calories_out_active": "kcal active",
    "calories_in": "kcal in", "protein_g": "g protein", "carbs_g": "g carbs", "fat_g": "g fat",
    "water_ml": "ml water", "sleep_hours": "h asleep", "sleep_deep_min": "min deep", "sleep_rem_min": "min REM",
    "sleep_light_min": "min light", "sleep_awake_min": "min awake", "other_sleep_min": "min other sleep",
    "weight_lb": "lb", "weight_kg": "kg", "body_fat_pct": "% fat", "resting_hr": "bpm resting",
    "hrv_ms": "ms HRV", "spo2_pct": "% SpO2", "respiratory_rate": "breaths/min", "vo2_max": "VO2 max",
}


def render_summary(day: HealthDay) -> str:
    """Plain text for a terminal. Tells 'no data' (Google has none) from 'not read' (the request failed)."""
    lines = [f"Health {day.day.isoformat()}"]
    for group, fields in FIELD_GROUPS.items():
        parts = []
        for field in fields:
            value = day.values[field]
            if _is_empty(value) or field == "sleep_end":
                continue
            if field == "exercise_sessions":
                parts.append("; ".join(" ".join(str(s).split()) for s in value))
            elif field == "sleep_start":
                end = day.values["sleep_end"]
                parts.append(f"{str(value)[11:16]} to {str(end)[11:16] if end else '?'}")
            else:
                parts.append(f"{value} {_LABELS[field]}{' (est.)' if field in day.estimated else ''}")
        unread = sorted({FIELD_TO_DATA_TYPE[f] for f in fields if f in day.unknown_fields})
        if unread:
            parts.append(f"not read: {', '.join(unread)}")
        lines.append(f"  {group.capitalize() + ':':<11}{', '.join(parts) or 'no data'}")
    return "\n".join(lines)
