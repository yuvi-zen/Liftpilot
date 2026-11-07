"""Small helpers shared by every module (no business logic here)."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timezone


def utc_now() -> str:
    """Wall-clock UTC timestamp used for audit records (microsecond resolution keeps ordering stable)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def jdumps(obj) -> str:
    """Canonical, compact JSON (stable hashes, small rows)."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def parse_date(text: str) -> date:
    return date.fromisoformat(str(text).strip())


def round_to(value: float, increment: float) -> float:
    """Round to the nearest multiple of `increment` (half rounds up, no banker's rounding)."""
    return round(math.floor(value / increment + 0.5) * increment, 4)


def fmt_kg(value) -> str:
    if value is None:
        return "-"
    return f"{value:g} kg"


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_text(text: str, limit: int = 200) -> str:
    """Strip control characters, collapse whitespace and cap length. Used for every untrusted string."""
    text = _CONTROL.sub("", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]
