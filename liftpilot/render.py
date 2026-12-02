"""Plain-text rendering for the CLI: current state, recommended next action, supporting evidence, approvals."""
from __future__ import annotations

import json

LINE = "-" * 100


def _plan_cell(it: dict) -> str:
    if it["weight_kg"] is None:
        return "no plan"
    return f"{it['sets']}x{it['target_reps']} @ {it['weight_kg']:g} kg"


def render_plan(plan: dict, with_evidence: bool = True) -> str:
    out = []
    cur_day = None
    for it in plan["items"]:
        day = it.get("day_label") or ""
        if day and day != cur_day:
            if cur_day is not None:
                out.append("")
            out.append(f"=== {day} ===")
            out.append(f"{'#':<2} {'Exercise':<26} {'Action':<9} {'Plan':<18} {'Decided by':<14} Why")
            cur_day = day
        elif cur_day is None and not out:
            out.append(f"{'#':<2} {'Exercise':<26} {'Action':<9} {'Plan':<18} {'Decided by':<14} Why")
        name = it["exercise_name"] + (f" (was {it['swapped_from']})" if it.get("swapped_from") else "")
        by = (plan.get("provider") or "llm") if it["source"] == "llm" else it["source"]
        out.append(f"{it['position']:<2} {name[:26]:<26} {it['action']:<9} {_plan_cell(it):<18} {by:<14} "
                   f"{it['rationale'][:120] if it['action'] != 'withheld' else it['rationale'][:60] + '...'}")
        if "new_exercise_estimate" in it.get("flags", []):
            out.append(f"{'':<2} {'':<26} note: new movement, starting load is an estimate; log how it felt")
    if with_evidence:
        out.append("")
        out.append("Evidence behind each line (last 3 sessions, failed lifts, missed sessions, earlier decisions; * = cited by the decision):")
        for it in plan["items"]:
            out.append(f"  {it['exercise_name']}:")
            for e in it["evidence"]:
                out.append(f"    {'*' if e.get('cited') else ' '} [{e['ref']}] {e['text']}")
    return "\n".join(out)


def render_cycle(res: dict, user: str) -> str:
    cyc, plan = res["cycle"], res.get("plan")
    out = [LINE, f"LiftPilot | user {user} | cycle {cyc['cycle_no']} | as of {cyc['as_of']} | phase {cyc['phase']} | "
           f"memory {'ON' if cyc['memory_enabled'] else 'OFF'} | decisions by {cyc['provider']}", LINE]
    ing = cyc["state"].get("ingest")
    if ing:
        out.append(f"INGESTED  {ing['new_sets']} new sets, {ing['duplicate_sets']} duplicate sets skipped, "
                   f"{ing['new_missed']} missed session(s), {ing['rejected_rows']} rejected row(s), "
                   f"{ing['quarantined']} quarantined, {ing['injection_flags']} instruction-like note(s) withheld")
    if res.get("status") == "already_processed":
        out.append("This exact log file was already processed (same SHA-256). Nothing was imported again.")
    for h in res.get("holds", []):
        scope = "the whole session" if h["scope"] == "*" else f"exercise {h['scope']}"
        out.append(f"SAFETY HOLD #{h['hold_id']} on {scope}: pain/injury was reported. I make no medical judgement; "
                   f"please rest and see a professional.")
    if plan:
        title = "BASELINE WORKOUT" if cyc["cycle_no"] == 0 else "RECOMMENDED NEXT WORKOUT"
        out += ["", f"{title} (proposal plan #{plan['plan_id']}, revision {plan['revision']}, "
                    f"{'APPROVED' if plan['decision'] == 'approved' else plan['decision'] or 'not approved yet'})",
                render_plan(plan)]
    if res.get("questions"):
        out += ["", "QUESTIONS FOR YOU (the agent will not guess):"]
        for q in res["questions"]:
            out.append(f"  Q{q['question_id']}: {q['question']}")
            out.append(f"       answer with: python -m liftpilot answer --user {user} --question {q['question_id']} "
                       f"--choice <{' | '.join(q['options'])}>")
    phase = cyc["phase"]
    if phase == "AWAITING_APPROVAL" and plan:
        out += ["", f"APPROVAL REQUIRED: python -m liftpilot approve --user {user} --plan {plan['plan_id']}"
                    f"   (or add --reject). Nothing is saved as your plan until you approve."]
    elif phase == "AWAITING_ANSWERS":
        out += ["", f"WAITING FOR YOUR ANSWERS, then run: python -m liftpilot resume --user {user}"]
    elif phase == "APPROVED_EXPORT_PENDING":
        out += ["", f"Approved, but the export failed. Retry safely with: python -m liftpilot resume --user {user}"]
    elif phase == "BLOCKED_SAFETY":
        out += ["", "No workout was planned because of the safety hold. Release it only after a professional cleared you."]
    return "\n".join(out)


def render_status(s: dict) -> str:
    out = [LINE, f"STATUS for {s['display_name']} ({s['user_id']})", LINE]
    p, e = s["profile"], s["equipment"]
    if p:
        out.append(f"Profile v{p['version']} (approved {p['approved_at']}): goal={p['goal']}, {p['days_per_week']} days/week, "
                   f"program={','.join(p['program'])}")
    if e:
        out.append(f"Equipment v{e['version']} (approved {e['approved_at']}): {', '.join(e['items'])}")
    if s["pending_profile"] or s["pending_equipment"]:
        out.append("PENDING approval: " + ", ".join(
            x for x in [f"profile v{s['pending_profile']['version']}" if s["pending_profile"] else "",
                        f"equipment v{s['pending_equipment']['version']}" if s["pending_equipment"] else ""] if x))
    hist = [h for h in s["equipment_history"] if h["status"] in ("approved", "superseded")]
    if len(hist) > 1:
        out.append("Equipment history: " + " -> ".join(
            f"v{h['version']}[{h['status']}{' ' + h['superseded_at'][:10] if h['superseded_at'] else ''}]" for h in hist))
    c = s["latest_cycle"]
    if c:
        out.append(f"Latest cycle: {c['cycle_no']} (as of {c['as_of']}, phase {c['phase']})")
    cp = s["current_plan"]
    if cp:
        out += ["", f"CURRENT APPROVED PLAN #{cp['plan_id']} (approved {cp['decided_at']}):", render_plan(cp, with_evidence=False)]
    pr = s["proposal"]
    if pr and pr["decision"] is None:
        out += ["", f"PENDING PROPOSAL #{pr['plan_id']} (needs your approval):", render_plan(pr)]
    if s["failed_lifts"]:
        out.append("Failed lifts remembered: " + "; ".join(
            f"{f['exercise_id']} {f['top_weight']:g} kg on {f['session_date']}" for f in s["failed_lifts"]))
    if s["missed"]:
        out.append("Missed sessions remembered: " + ", ".join(m["session_date"] for m in s["missed"]))
    for h in s["holds"]:
        out.append(f"OPEN SAFETY HOLD #{h['hold_id']} scope={h['scope']} since {h['session_date']}")
    for q in s["open_questions"]:
        out.append(f"OPEN QUESTION Q{q['question_id']}: {q['question']}")
    out.append("Stored: " + ", ".join(f"{k}={v}" for k, v in s["counts"].items()))
    return "\n".join(out)


def render_log(rows) -> str:
    out = [f"{'id':>5}  {'timestamp (UTC)':<27} {'actor':<6} {'kind':<13} {'name':<28} {'status':<17} detail"]
    for r in rows:
        detail = (r["detail_json"] or "")[:90]
        out.append(f"{r['log_id']:>5}  {r['ts']:<27} {r['actor']:<6} {r['kind']:<13} {r['name']:<28} {r['status']:<17} {detail}")
    return "\n".join(out)


def to_json(obj) -> str:
    return json.dumps(obj, indent=2, default=str, ensure_ascii=False)
