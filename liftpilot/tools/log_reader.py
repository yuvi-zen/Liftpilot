"""Tool 1 - log_reader: the real READ integration (local files). All file contents are UNTRUSTED.

Reads three kinds of local files: the workout log CSV, the exercise catalogue CSV and the onboarding profile
JSON. Every file is hashed (idempotency key), size/row capped, validated field by field, and every free-text
cell is sanitised and screened. Bad rows are rejected with a reason instead of being guessed.
"""
from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .. import config
from ..actionlog import ToolError
from ..safety import classify_note
from ..util import clean_text, parse_date, sha256_bytes


class LogFormatError(ToolError):
    pass


@dataclass
class LogRow:
    line: int
    date: str
    status: str                      # done | missed | note
    session: str = ""
    exercise_id: str | None = None
    set_no: int | None = None
    reps: int | None = None
    weight_kg: float | None = None
    difficulty: int | None = None
    note: str = ""
    note_flag: str = ""              # '', 'pain', 'injection'


@dataclass
class ParsedLog:
    filename: str
    sha256: str
    byte_size: int
    rows: list[LogRow]
    rejected: list[dict] = field(default_factory=list)
    intra_conflicts: list[dict] = field(default_factory=list)
    injection_flags: int = 0

    @property
    def set_rows(self) -> list[LogRow]:
        return [r for r in self.rows if r.status == "done" and r.exercise_id]

    @property
    def missed_rows(self) -> list[LogRow]:
        return [r for r in self.rows if r.status == "missed"]


REQUIRED_LOG_COLUMNS = {"date", "exercise_id", "set_no", "reps", "weight_kg", "difficulty", "status", "note"}
REQUIRED_CATALOGUE_COLUMNS = {"exercise_id", "name", "muscle_group", "movement_pattern", "equipment_required",
                              "increment_kg", "default_sets", "default_reps", "load_ratio"}


def _read_bytes(path: str | Path) -> tuple[bytes, str]:
    p = Path(path)
    if not p.is_file():
        raise ToolError(f"file not found: {p.name}")
    data = p.read_bytes()
    if len(data) > config.MAX_LOG_BYTES:
        raise LogFormatError(f"{p.name} is larger than {config.MAX_LOG_BYTES} bytes")
    if b"\x00" in data:
        raise LogFormatError(f"{p.name} looks binary (NUL byte)")
    return data, p.name


def _csv_rows(data: bytes, required: set[str], name: str):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise LogFormatError(f"{name} is not valid UTF-8") from exc
    reader = csv.DictReader(io.StringIO(text), restkey="__extra__")
    header = {h.strip().lower() for h in (reader.fieldnames or [])}
    missing = required - header
    if missing:
        raise LogFormatError(f"{name}: missing columns {sorted(missing)}")
    rows = []
    for i, raw in enumerate(reader, start=2):
        if i - 1 > config.MAX_LOG_ROWS:
            raise LogFormatError(f"{name}: more than {config.MAX_LOG_ROWS} rows")
        cleaned = {(k or "").strip().lower(): (v if isinstance(v, str) else "").strip() for k, v in raw.items()}
        if "__extra__" in raw:                      # more cells than headers (e.g. an unquoted comma in a note)
            cleaned["__extra__"] = "1"
        rows.append((i, cleaned))
    return rows


def read_log(path: str | Path) -> ParsedLog:
    data, name = _read_bytes(path)
    parsed = ParsedLog(filename=name, sha256=sha256_bytes(data), byte_size=len(data), rows=[])
    seen: dict[tuple, LogRow] = {}
    for line, raw in _csv_rows(data, REQUIRED_LOG_COLUMNS, name):
        try:
            row = _parse_log_row(line, raw)
        except ValueError as exc:
            parsed.rejected.append({"line": line, "reason": str(exc)})
            continue
        if row.note_flag == "injection":
            parsed.injection_flags += 1
        if row.status == "done" and row.exercise_id:
            key = (row.date, row.exercise_id, row.set_no)
            if key in seen:
                prev = seen[key]
                if (prev.reps, prev.weight_kg, prev.difficulty) == (row.reps, row.weight_kg, row.difficulty):
                    parsed.rejected.append({"line": line, "reason": "exact duplicate row in the same file"})
                else:
                    parsed.intra_conflicts.append({
                        "date": row.date, "exercise_id": row.exercise_id, "set_no": row.set_no,
                        "first": {"reps": prev.reps, "weight_kg": prev.weight_kg},
                        "second": {"reps": row.reps, "weight_kg": row.weight_kg}})
                continue
            seen[key] = row
        parsed.rows.append(row)
    return parsed


def _parse_log_row(line: int, raw: dict) -> LogRow:
    if raw.get("__extra__"):
        raise ValueError("row has more cells than the header (unquoted comma?)")
    status = (raw.get("status") or "done").lower()
    if status not in ("done", "missed", "note"):
        raise ValueError(f"unknown status '{clean_text(status, 20)}'")
    try:
        day = parse_date(raw.get("date", ""))
    except ValueError:
        raise ValueError("date is not ISO YYYY-MM-DD")
    note = clean_text(raw.get("note", ""), config.MAX_NOTE_CHARS)
    row = LogRow(line=line, date=day.isoformat(), status=status, session=clean_text(raw.get("session", ""), 20),
                 note=note, note_flag=classify_note(note))
    if status in ("missed", "note"):
        ex = clean_text(raw.get("exercise_id", ""), 12).upper()
        row.exercise_id = ex or None
        return row
    ex = clean_text(raw.get("exercise_id", ""), 12).upper()
    if not ex or not ex.replace("_", "").isalnum():
        raise ValueError("exercise_id missing or invalid")
    try:
        set_no = int(raw["set_no"]); reps = int(raw["reps"]); weight = float(raw["weight_kg"])
        difficulty = int(raw["difficulty"])
    except (KeyError, ValueError):
        raise ValueError("set_no/reps/weight_kg/difficulty must be numbers")
    if not (1 <= set_no <= 20):
        raise ValueError("set_no out of range 1..20")
    if not (0 <= reps <= 100):
        raise ValueError("reps out of range 0..100")
    if not (0 <= weight <= 1000):
        raise ValueError("weight_kg out of range 0..1000")
    if not (1 <= difficulty <= 5):
        raise ValueError("difficulty must be 1..5")
    row.exercise_id, row.set_no, row.reps, row.weight_kg, row.difficulty = ex, set_no, reps, weight, difficulty
    return row


# ---------------------------------------------------------------------------------------------------
class CatalogueRow(BaseModel):
    model_config = ConfigDict(extra="ignore")
    exercise_id: str
    name: str
    muscle_group: str
    movement_pattern: str
    equipment_required: str
    increment_kg: float = Field(gt=0)
    default_sets: int = Field(ge=1, le=10)
    default_reps: int = Field(ge=1, le=30)
    load_ratio: float = Field(gt=0)

    @field_validator("exercise_id")
    @classmethod
    def _id(cls, v: str) -> str:
        v = v.strip().upper()
        if not v.replace("_", "").isalnum() or len(v) > 12:
            raise ValueError("bad exercise_id")
        return v

    @field_validator("name", "muscle_group", "movement_pattern", "equipment_required")
    @classmethod
    def _txt(cls, v: str) -> str:
        return clean_text(v, 80)


def read_catalogue(path: str | Path) -> tuple[list[CatalogueRow], str, int, str, int]:
    """Returns (rows, sha256, size, filename, rejected_count)."""
    data, name = _read_bytes(path)
    rows, rejected = [], 0
    seen = set()
    for line, raw in _csv_rows(data, REQUIRED_CATALOGUE_COLUMNS, name):
        if raw.get("__extra__"):
            rejected += 1
            continue
        try:
            row = CatalogueRow(**{k: raw.get(k, "") for k in REQUIRED_CATALOGUE_COLUMNS})
        except ValidationError:
            rejected += 1
            continue
        if row.exercise_id in seen:
            rejected += 1
            continue
        seen.add(row.exercise_id)
        rows.append(row)
    if not rows:
        raise LogFormatError(f"{name}: no valid catalogue rows")
    return rows, sha256_bytes(data), len(data), name, rejected


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(pattern=r"^[a-z0-9_-]{2,32}$")
    display_name: str = Field(min_length=1, max_length=60)
    goal: str = Field(min_length=2, max_length=40)
    days_per_week: int = Field(ge=1, le=7)
    split: str = Field(default="auto", min_length=2, max_length=32)
    units: str = "kg"
    equipment: list[str] = Field(min_length=1, max_length=30)
    program: list[str] = Field(min_length=1, max_length=30)
    starting_weights_kg: dict[str, float]

    @field_validator("equipment")
    @classmethod
    def _eq(cls, v: list[str]) -> list[str]:
        return sorted({clean_text(x, 30).lower() for x in v if clean_text(x, 30)})

    @field_validator("program")
    @classmethod
    def _prog(cls, v: list[str]) -> list[str]:
        return [x.strip().upper() for x in v]


def read_profile(path: str | Path) -> tuple[ProfileInput, str, int, str]:
    data, name = _read_bytes(path)
    try:
        profile = ProfileInput(**json.loads(data.decode("utf-8-sig")))
    except (ValueError, ValidationError) as exc:
        raise LogFormatError(f"{name}: invalid profile ({str(exc)[:200]})") from exc
    for ex in profile.program:
        if ex not in {k.upper() for k in profile.starting_weights_kg}:
            raise LogFormatError(f"{name}: program exercise {ex} has no starting weight")
    profile.starting_weights_kg = {k.upper(): float(v) for k, v in profile.starting_weights_kg.items()}
    return profile, sha256_bytes(data), len(data), name
