"""Deterministic training split definitions and day-distribution logic.

All day assignments are computed deterministically from the user's chosen split,
days_per_week, and the exercise catalogue's muscle_group / movement_pattern.
"""
from __future__ import annotations

SPLITS: dict[str, dict] = {
    "auto": {
        "id": "auto",
        "label": "Auto (match days/week)",
        "recommended_days": 3,
        "description": "Full Body for 1-3 days, Upper/Lower for 4 days, Push/Pull/Legs for 5-6 days.",
        "presets": ["SQ", "BP", "BR", "OHP", "LPD", "RDL"],
    },
    "full_body": {
        "id": "full_body",
        "label": "Full Body",
        "recommended_days": 3,
        "description": "Balanced compound movements across each training day.",
        "presets": ["SQ", "BP", "BR", "OHP", "LPD", "RDL", "GSQ", "DBP", "SCR", "PLK"],
    },
    "upper_lower": {
        "id": "upper_lower",
        "label": "Upper / Lower",
        "recommended_days": 4,
        "description": "Alternates Upper Body (chest, back, shoulders, arms) and Lower Body (legs, core).",
        "presets": ["BP", "BR", "OHP", "LPD", "IDBP", "SCR", "DBC", "TPD", "SQ", "RDL", "LP", "LC", "CR", "PLK"],
    },
    "ppl": {
        "id": "ppl",
        "label": "Push / Pull / Legs",
        "recommended_days": 3,
        "description": "Push (chest, shoulders, triceps), Pull (back, biceps), and Legs (quads, hamstrings, calves).",
        "presets": ["BP", "IDBP", "BOHP", "LR", "TPD", "BR", "LPD", "SCR", "FP", "DBC", "SQ", "RDL", "BSS", "LC", "CR"],
    },
    "push_pull": {
        "id": "push_pull",
        "label": "Push / Pull",
        "recommended_days": 4,
        "description": "Push + Quads paired against Pull + Posterior Chain.",
        "presets": ["SQ", "BP", "OHP", "IDBP", "LP", "TPD", "RDL", "BR", "LPD", "SCR", "DBC", "LC"],
    },
    "arnold": {
        "id": "arnold",
        "label": "Arnold Split",
        "recommended_days": 6,
        "description": "Day 1: Chest & Back · Day 2: Shoulders & Arms · Day 3: Legs & Core.",
        "presets": ["BP", "IDBP", "BR", "LPD", "SCR", "BOHP", "LR", "BC", "DBC", "TPD", "SQ", "RDL", "BSS", "CR", "PLK"],
    },
    "bro_split": {
        "id": "bro_split",
        "label": "Body-Part (Bro) Split",
        "recommended_days": 5,
        "description": "Dedicated days for Chest, Back, Shoulders, Legs, and Arms.",
        "presets": ["BP", "IDBP", "CF", "BR", "LPD", "SCR", "BOHP", "LR", "FP", "SQ", "RDL", "LP", "LC", "BC", "DBC", "TPD"],
    },
}


def resolve_split(split: str | None, days_per_week: int) -> str:
    s = (split or "auto").strip().lower()
    if s not in SPLITS:
        s = "auto"
    if s == "auto":
        if days_per_week <= 3:
            return "full_body"
        if days_per_week == 4:
            return "upper_lower"
        return "ppl"
    return s


def _bucket_for(cat_row: dict, split_id: str) -> str:
    mg = (cat_row.get("muscle_group") or "").lower()
    mp = (cat_row.get("movement_pattern") or "").lower()
    if split_id == "upper_lower":
        if mg in {"legs", "calves", "core"} or mp in {"squat", "hinge", "core"}:
            return "Lower"
        return "Upper"
    if split_id == "ppl":
        if mg in {"legs", "calves", "core"} or mp in {"squat", "hinge", "core"}:
            return "Legs"
        if mg in {"back", "biceps"} or mp in {"horizontal_pull", "vertical_pull"}:
            return "Pull"
        return "Push"
    if split_id == "push_pull":
        if mp in {"squat", "horizontal_push", "vertical_push"} or mg in {"chest", "shoulders", "triceps"}:
            return "Push & Quads"
        return "Pull & Posterior"
    if split_id == "arnold":
        if mg in {"chest", "back"}:
            return "Chest & Back"
        if mg in {"shoulders", "biceps", "triceps"}:
            return "Shoulders & Arms"
        return "Legs & Core"
    if split_id == "bro_split":
        if mg == "chest":
            return "Chest"
        if mg == "back":
            return "Back"
        if mg == "shoulders":
            return "Shoulders"
        if mg in {"biceps", "triceps"}:
            return "Arms"
        return "Legs"
    return "Full Body"


_BUCKET_ORDER = {
    "full_body": ["Full Body"],
    "upper_lower": ["Upper", "Lower"],
    "ppl": ["Push", "Pull", "Legs"],
    "push_pull": ["Push & Quads", "Pull & Posterior"],
    "arnold": ["Chest & Back", "Shoulders & Arms", "Legs & Core"],
    "bro_split": ["Chest", "Back", "Shoulders", "Legs", "Arms"],
}


def assign_days(items: list[dict], catalogue: dict[str, dict], split: str | None, days_per_week: int) -> list[dict]:
    """Assign `day_label` to each plan item and return items ordered by training day.

    Preserves relative order within each day and renumbers `position` 1..N if present.
    """
    if not items:
        return items
    sid = resolve_split(split, days_per_week)

    if sid == "full_body":
        # Preserve original order for compact auto full-body programs (<=6 lifts);
        # otherwise split into Full Body A / B (or C) so sessions stay focused.
        is_auto = (split or "auto").strip().lower() == "auto"
        n_days = 1 if (days_per_week <= 1 or len(items) < 4 or (is_auto and len(items) <= 6)) else (
            2 if len(items) < 9 or days_per_week == 2 else min(3, days_per_week))
        if n_days == 1:
            out = [{**it, "day_label": "Day 1 · Full Body"} for it in items]
        else:
            buckets: list[list[dict]] = [[] for _ in range(n_days)]
            for idx, it in enumerate(items):
                buckets[idx % n_days].append(it)
            out = []
            for d_idx, grp in enumerate(buckets, start=1):
                lbl = f"Day {d_idx} · Full Body {chr(64 + d_idx)}"
                out.extend({**it, "day_label": lbl} for it in grp)
        for pos, it in enumerate(out, start=1):
            it["position"] = pos
        return out

    order = _BUCKET_ORDER[sid]
    grouped: dict[str, list[dict]] = {b: [] for b in order}
    for it in items:
        cat_row = catalogue.get(it["exercise_id"], {})
        b = _bucket_for(cat_row, sid)
        grouped.setdefault(b, []).append(it)

    # If user trains e.g. 4 days/week on Upper/Lower and has >=4 exercises in a bucket, split into A/B.
    use_ab = days_per_week >= len(order) * 2
    day_groups: list[tuple[str, list[dict]]] = []
    if use_ab:
        # Interleave A and B cycles: Day 1 Upper A, Day 2 Lower A, Day 3 Upper B, Day 4 Lower B
        a_side, b_side = [], []
        for b in order:
            grp = grouped.get(b, [])
            if not grp:
                continue
            if len(grp) >= 4:
                half = (len(grp) + 1) // 2
                a_side.append((f"{b} A", grp[:half]))
                b_side.append((f"{b} B", grp[half:]))
            else:
                a_side.append((b, grp))
        day_groups = a_side + b_side
    else:
        day_groups = [(b, grouped[b]) for b in order if grouped.get(b)]

    out: list[dict] = []
    for d_idx, (label, grp) in enumerate(day_groups, start=1):
        full_label = f"Day {d_idx} · {label}"
        out.extend({**it, "day_label": full_label} for it in grp)
    for pos, it in enumerate(out, start=1):
        it["position"] = pos
    return out


def split_options() -> list[dict]:
    return [
        {k: v for k, v in s.items()}
        for s in SPLITS.values()
    ]

