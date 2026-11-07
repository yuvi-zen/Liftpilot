"""Tool 2 - calculator: ALL arithmetic and training rules live here, in plain Python.

The LLM never computes a weight. It only chooses among `allowed_actions` that this module derives from the
evidence, and every candidate weight it could pick (progress/repeat/deload/swap) is calculated here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from .. import config
from ..util import round_to

# ------------------------------------------------------------------ basic maths ---------------------------


def epley_e1rm(weight: float, reps: int) -> float:
    """Estimated one-rep max (Epley): w * (1 + reps/30); one rep is the weight itself."""
    if reps <= 0:
        return 0.0
    return round(weight if reps == 1 else weight * (1 + reps / 30), 1)


def session_volume(sets: list[tuple[int, float]]) -> float:
    """Volume load = sum(reps * weight) over all sets. `sets` = [(reps, weight_kg), ...]."""
    return round(sum(r * w for r, w in sets), 1)


def progress_weight(last_weight: float, increment: float) -> float:
    return round(last_weight + increment, 4)


def deload_weight(reference: float, increment: float, factor: float = config.DELOAD_FACTOR) -> float:
    """90 % of the reference, rounded to the plate increment, and always strictly lighter than the reference."""
    w = round_to(reference * factor, increment)
    if w >= reference:
        w = round(reference - increment, 4)
    return max(w, increment)


def swap_start_weight(reference: float, source_ratio: float, target_ratio: float, target_increment: float) -> float:
    """Start load for a replacement exercise: the equivalent load, cut to 90 % (it is a new movement)."""
    est = reference * (target_ratio / source_ratio) * config.SWAP_CONSERVATISM
    return max(round_to(est, target_increment), target_increment)


# ------------------------------------------------------------------ outcome of one exercise in one session --


def classify_outcome(reps: list[int], weights: list[float], difficulties: list[int],
                     planned_sets: int | None, target_reps: int | None) -> dict:
    """Judge one exercise in one session against the approved plan target.

    success  - every planned set reached the target reps
    partial  - exactly one set missed the target by exactly one rep
    failed   - two or more sets missed, or any set missed by 2+ reps, or planned sets were not all done
    unknown  - no approved target available (memory disabled)
    """
    completed = len(reps)
    failed_sets = 0 if target_reps is None else sum(1 for r in reps if r < target_reps)
    max_deficit = 0 if target_reps is None else max([target_reps - r for r in reps] + [0])
    if target_reps is None or planned_sets is None:
        result = "unknown"
    elif completed < planned_sets:
        result = "failed" if failed_sets > 0 else "partial"
    elif failed_sets == 0:
        result = "success"
    elif failed_sets == 1 and max_deficit == 1:
        result = "partial"
    else:
        result = "failed"
    top_weight = max(weights) if weights else 0.0
    return {
        "result": result,
        "failed_sets": failed_sets,
        "max_deficit": max_deficit,
        "sets_completed": completed,
        "top_weight": top_weight,
        "avg_difficulty": round(sum(difficulties) / len(difficulties), 2) if difficulties else 0.0,
        "volume_kg": session_volume(list(zip(reps, weights))),
        "e1rm_kg": max([epley_e1rm(w, r) for r, w in zip(reps, weights)] + [0.0]),
    }


def detect_conflicts(outcome: dict, planned_weight: float | None) -> list[str]:
    """Hard conflicts that must be asked about instead of trusted (the outcome is quarantined)."""
    codes = []
    if planned_weight and planned_weight > 0:
        for w in (outcome["top_weight"],):
            if abs(w - planned_weight) / planned_weight > config.IMPLAUSIBLE_WEIGHT_RATIO:
                codes.append("IMPLAUSIBLE_WEIGHT")
    if outcome["result"] == "failed" and outcome["avg_difficulty"] <= config.EASY_RATING:
        codes.append("CONTRADICTORY_RATING")
    return codes


# ------------------------------------------------------------------ signals + allowed actions ---------------


@dataclass
class Signals:
    exercise_id: str
    name: str
    available: bool = True
    held: bool = False
    has_history: bool = False
    result_known: bool = True
    last: dict | None = None                   # most recent valid performed outcome
    last_not_performed: bool = False           # plan asked for it, last done session skipped it
    consecutive_successes: int = 0
    consecutive_failures: int = 0
    failure_in_window: bool = False
    last_failed: dict | None = None
    last_success_weight: float | None = None
    days_since_last: int | None = None
    missed_since_last: int = 0
    layoff: bool = False
    e1rm_trend: list[float] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    reference_weight: float = 0.0              # weight used for repeat when nothing was performed yet
    increment: float = 2.5
    rejected_actions: list[str] = field(default_factory=list)   # user rejected these last time


def compute_signals(*, exercise_id: str, name: str, increment: float, history: list[dict], as_of: date,
                    missed_dates: list[str], available: bool, held: bool, conflicts: list[str],
                    reference_weight: float, last_not_performed: bool,
                    rejected_actions: list[str] | None = None) -> Signals:
    """`history` = valid performed outcomes, NEWEST FIRST, already limited to what the memory view returned."""
    s = Signals(exercise_id=exercise_id, name=name, available=available, held=held, conflicts=conflicts,
                reference_weight=reference_weight, increment=increment, last_not_performed=last_not_performed,
                rejected_actions=rejected_actions or [])
    performed = [h for h in history if h["result"] not in ("not_performed", "unplanned")]
    if performed:
        s.has_history = True
        s.last = performed[0]
        s.result_known = performed[0]["result"] != "unknown"
        for h in performed:
            if h["result"] == "success":
                s.consecutive_successes += 1
            else:
                break
        for h in performed:
            if h["result"] == "failed":
                s.consecutive_failures += 1
            else:
                break
        window = performed[: config.HISTORY_WINDOW]
        failed = [h for h in window if h["result"] == "failed"]
        s.failure_in_window = bool(failed)
        s.last_failed = failed[0] if failed else None
        succ = [h for h in performed if h["result"] in ("success", "unknown")]
        s.last_success_weight = succ[0]["top_weight"] if succ else None
        s.e1rm_trend = [h["e1rm_kg"] for h in reversed(window)]
        last_date = date.fromisoformat(performed[0]["session_date"])
        s.days_since_last = (as_of - last_date).days
        s.missed_since_last = sum(1 for d in missed_dates if last_date < date.fromisoformat(d) <= as_of)
        s.layoff = s.days_since_last >= config.LAYOFF_DAYS or s.missed_since_last >= config.LAYOFF_MISSED
    return s


def allowed_actions(s: Signals, swap_candidate_count: int) -> tuple[list[str], str]:
    """Return (allowed actions, reason). An empty list means 'blocked by safety'. First matching rule wins.

    This is the deterministic policy envelope: whatever the LLM answers must fall inside it.
    """
    can_swap = swap_candidate_count > 0
    if s.held:
        return [], "open safety hold: pain/injury was reported; no plan is made for this exercise"
    if s.conflicts:
        return ["ask"], f"conflicting evidence ({', '.join(s.conflicts)}): ask instead of assuming"
    if not s.available:
        return (["swap"], "required equipment is not available: swap needed") if can_swap else \
               ([], "required equipment is not available and the catalogue has no replacement that fits")
    if not s.has_history:
        return ["repeat"], "no completed session yet: start at the approved/planned weight"
    if s.last_not_performed:
        return ["repeat"], "the last planned session skipped this exercise: hold the weight"
    last = s.last or {}
    result = last.get("result")
    if result == "failed":
        acts = ["deload"] if (s.consecutive_failures >= 2 or s.missed_since_last >= 1 or s.layoff) else ["repeat", "deload"]
        if can_swap:
            acts.append("swap")
        return acts, "failed lift: repeating blindly is not allowed after a repeat failure or a missed session"
    if result == "partial":
        acts = ["repeat"]
        if last.get("avg_difficulty", 5) <= config.EASY_RATING:
            acts.append("ask")          # missed a rep but rated it easy: unclear, the agent may ask
        if s.layoff:
            acts.append("deload")
        return acts, "one set was one rep short: no progression"
    # success or unknown (unknown = target not available because memory is disabled)
    if s.layoff:
        return ["repeat", "deload"], "layoff (>=14 days or >=2 missed sessions): no progression"
    if s.missed_since_last >= 1:
        return ["repeat"], "a planned session was missed since this lift was last done: hold the weight"
    if last.get("avg_difficulty", 0) >= config.DIFFICULTY_TOO_HARD:
        return ["repeat"], "rated 5/5 difficulty: do not add load"
    return ["progress", "repeat"], "all sets completed at a manageable difficulty"


def candidate_weights(s: Signals, plan_weight: float | None) -> dict:
    """Every weight the agent could propose for this exercise. All derived here, none by the LLM."""
    last_weight = s.last["top_weight"] if s.last else (plan_weight if plan_weight is not None else s.reference_weight)
    out = {"repeat": last_weight, "progress": progress_weight(last_weight, s.increment)}
    ref = s.last_failed["top_weight"] if s.last_failed else last_weight
    out["deload"] = deload_weight(ref, s.increment)
    return {k: round(v, 4) for k, v in out.items()}


def rank_swap_candidates(source: dict, candidates: list[dict]) -> list[dict]:
    """Order replacement exercises: same muscle group first, then closest load ratio to the original."""
    import math

    def key(c):
        return (0 if c["muscle_group"] == source["muscle_group"] else 1,
                abs(math.log(c["load_ratio"] / source["load_ratio"])), c["exercise_id"])

    ranked = sorted(candidates, key=key)
    for i, c in enumerate(ranked, start=1):
        c["rank"] = i
    return ranked
