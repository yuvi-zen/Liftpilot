import pytest

from liftpilot.tools import calculator as calc
from datetime import date


def test_epley_and_volume():
    assert calc.epley_e1rm(100, 5) == 116.7
    assert calc.epley_e1rm(100, 1) == 100
    assert calc.epley_e1rm(100, 0) == 0.0
    assert calc.session_volume([(5, 60), (5, 60), (5, 60)]) == 900.0


@pytest.mark.parametrize("ref,inc,expected", [(52.5, 2.5, 47.5), (65, 5, 60), (14, 2, 12)])
def test_deload_is_90_percent_rounded_and_strictly_lighter(ref, inc, expected):
    w = calc.deload_weight(ref, inc)
    assert w == expected and w < ref


def test_deload_never_goes_below_one_increment():
    assert calc.deload_weight(2.5, 2.5) == 2.5


def test_progress_and_swap_start():
    assert calc.progress_weight(50, 2.5) == 52.5
    # 65 kg squat -> leg press: 65 * 1.6 * 0.9 = 93.6 -> nearest 5 = 95
    assert calc.swap_start_weight(65, 1.0, 1.6, 5) == 95
    # never below one increment
    assert calc.swap_start_weight(1, 1.0, 0.1, 2) == 2


def test_classify_outcome():
    ok = calc.classify_outcome([5, 5, 5], [60] * 3, [3, 3, 3], 3, 5)
    assert ok["result"] == "success" and ok["failed_sets"] == 0
    partial = calc.classify_outcome([5, 5, 4], [60] * 3, [3, 3, 3], 3, 5)
    assert partial["result"] == "partial"
    failed = calc.classify_outcome([5, 4, 3], [52.5] * 3, [5, 5, 5], 3, 5)
    assert failed["result"] == "failed" and failed["failed_sets"] == 2 and failed["max_deficit"] == 2
    incomplete = calc.classify_outcome([5, 5], [60, 60], [3, 3], 3, 5)
    assert incomplete["result"] == "partial"
    unknown = calc.classify_outcome([5, 5, 5], [60] * 3, [3, 3, 3], None, None)
    assert unknown["result"] == "unknown"


def test_detect_conflicts():
    out = calc.classify_outcome([5, 5, 5], [525] * 3, [3, 3, 3], 3, 5)
    assert calc.detect_conflicts(out, 52.5) == ["IMPLAUSIBLE_WEIGHT"]
    bad = calc.classify_outcome([3, 3, 3], [50] * 3, [1, 1, 1], 3, 5)
    assert calc.detect_conflicts(bad, 50) == ["CONTRADICTORY_RATING"]
    assert calc.detect_conflicts(calc.classify_outcome([5, 5, 5], [52.5] * 3, [3, 3, 3], 3, 5), 52.5) == []


def _hist(result, diff=3, d="2026-10-07", weight=60, failed=0, reps=(5, 5, 5)):
    return {"result": result, "avg_difficulty": diff, "session_date": d, "top_weight": weight, "failed_sets": failed,
            "e1rm_kg": 70.0, "reps": list(reps), "target_reps": 5}


def sig(history, missed=(), as_of="2026-10-11", available=True, held=False, conflicts=None, last_np=False):
    return calc.compute_signals(exercise_id="X", name="X", increment=2.5, history=history, as_of=date.fromisoformat(as_of),
                                missed_dates=list(missed), available=available, held=held, conflicts=conflicts or [],
                                reference_weight=50, last_not_performed=last_np)


@pytest.mark.parametrize("history,kw,cands,expected", [
    ([], {}, 0, ["repeat"]),                                             # no history yet
    ([_hist("success", 2)], {}, 0, ["progress", "repeat"]),
    ([_hist("success", 4)], {}, 0, ["progress", "repeat"]),
    ([_hist("success", 5)], {}, 0, ["repeat"]),                          # 5/5 never progresses
    ([_hist("success", 2)], {"missed": ["2026-10-09"]}, 0, ["repeat"]),  # missed session since last
    ([_hist("success", 2, d="2026-09-20")], {}, 0, ["repeat", "deload"]),  # 21-day layoff
    ([_hist("failed", 5)], {}, 0, ["repeat", "deload"]),
    ([_hist("failed", 5)], {"missed": ["2026-10-09"]}, 1, ["deload", "swap"]),
    ([_hist("failed", 5), _hist("failed", 5, d="2026-10-05")], {}, 1, ["deload", "swap"]),
    ([_hist("partial", 3)], {}, 0, ["repeat"]),
    ([_hist("partial", 2)], {}, 0, ["repeat", "ask"]),                   # missed a rep but rated easy -> may ask
    ([_hist("success", 2)], {"available": False}, 2, ["swap"]),
    ([_hist("success", 2)], {"available": False}, 0, []),                # no replacement -> nothing planned
    ([_hist("success", 2)], {"held": True}, 3, []),                      # safety hold -> nothing planned
    ([_hist("success", 2)], {"conflicts": ["IMPLAUSIBLE_WEIGHT"]}, 3, ["ask"]),
    ([_hist("success", 2)], {"last_np": True}, 0, ["repeat"]),
])
def test_allowed_actions_policy_table(history, kw, cands, expected):
    allowed, reason = calc.allowed_actions(sig(history, **kw), cands)
    assert allowed == expected, reason


def test_candidate_weights_use_failed_weight_for_deload_and_last_weight_for_repeat():
    s = sig([_hist("failed", 5, weight=52.5)])
    w = calc.candidate_weights(s, 52.5)
    assert w == {"repeat": 52.5, "progress": 55.0, "deload": 47.5}


def test_rank_swap_candidates_prefers_same_muscle_then_closest_ratio():
    src = {"muscle_group": "legs", "load_ratio": 1.0}
    cands = [{"exercise_id": "GSQ", "muscle_group": "legs", "load_ratio": 0.3},
             {"exercise_id": "LP", "muscle_group": "legs", "load_ratio": 1.6},
             {"exercise_id": "XX", "muscle_group": "arms", "load_ratio": 1.0}]
    ranked = calc.rank_swap_candidates(src, cands)
    assert [c["exercise_id"] for c in ranked] == ["LP", "GSQ", "XX"]
    assert [c["rank"] for c in ranked] == [1, 2, 3]
