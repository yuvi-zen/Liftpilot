"""Tests for training splits, day distribution, and expanded catalogue."""
from __future__ import annotations

import json

from conftest import CATALOGUE, make_agent
from liftpilot.splits import assign_days, resolve_split
from liftpilot.tools.log_reader import read_catalogue


def _cat_dict() -> dict[str, dict]:
    rows, *_ = read_catalogue(CATALOGUE)
    return {r.exercise_id: {"exercise_id": r.exercise_id, "muscle_group": r.muscle_group,
                            "movement_pattern": r.movement_pattern} for r in rows}


def test_upper_lower_distribution():
    cat = _cat_dict()
    items = [{"exercise_id": e, "position": i + 1} for i, e in enumerate(["SQ", "BP", "RDL", "BR", "OHP", "LP"])]
    out = assign_days(items, cat, "upper_lower", 4)
    by_ex = {x["exercise_id"]: x["day_label"] for x in out}
    assert "Upper" in by_ex["BP"] and "Upper" in by_ex["BR"] and "Upper" in by_ex["OHP"]
    assert "Lower" in by_ex["SQ"] and "Lower" in by_ex["RDL"] and "Lower" in by_ex["LP"]


def test_ppl_distribution():
    cat = _cat_dict()
    items = [{"exercise_id": e, "position": i + 1} for i, e in enumerate(["SQ", "BP", "BR", "OHP", "LPD", "RDL", "DBC", "TPD"])]
    out = assign_days(items, cat, "ppl", 3)
    by_ex = {x["exercise_id"]: x["day_label"] for x in out}
    assert "Push" in by_ex["BP"] and "Push" in by_ex["OHP"] and "Push" in by_ex["TPD"]
    assert "Pull" in by_ex["BR"] and "Pull" in by_ex["LPD"] and "Pull" in by_ex["DBC"]
    assert "Legs" in by_ex["SQ"] and "Legs" in by_ex["RDL"]


def test_auto_split_resolves_by_days():
    assert resolve_split("auto", 3) == "full_body"
    assert resolve_split("auto", 4) == "upper_lower"
    assert resolve_split("auto", 6) == "ppl"


def test_onboard_and_change_split(make_agent, tmp_path):
    a = make_agent()
    prof = {
        "user_id": "tester",
        "display_name": "Tester",
        "goal": "hypertrophy",
        "days_per_week": 4,
        "split": "upper_lower",
        "units": "kg",
        "equipment": ["barbell", "flat_bench", "squat_rack", "cable_machine", "dumbbells"],
        "program": ["SQ", "BP", "BR", "OHP", "LPD", "RDL"],
        "starting_weights_kg": {"SQ": 60, "BP": 50, "BR": 50, "OHP": 16, "LPD": 45, "RDL": 60},
    }
    p = tmp_path / "profile.json"
    p.write_text(json.dumps(prof), encoding="utf-8")
    a.onboard(str(p), str(CATALOGUE))
    res = a.approve_baseline("tester", as_of="2026-10-01")
    days = {i["exercise_id"]: i["day_label"] for i in res["plan"]["items"]}
    assert "Upper" in days["BP"] and "Lower" in days["SQ"]

    chg = a.propose_profile_change("tester", split="ppl", days=3, reason="try ppl")
    assert chg["new"]["split"] == "ppl"
    a.approve_change("tester", "profile", chg["profile_id"], True)
    assert a.mem.current_profile("tester")["split"] == "ppl"

