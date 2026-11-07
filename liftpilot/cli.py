"""Command line interface. Every invocation is a fresh process: all continuity comes from SQLite."""
from __future__ import annotations

import argparse
import dataclasses
import os
import sys

from . import config
from .actionlog import FaultInjector, ToolError
from .agent import AgentError, Coordinator
from .memory import ApprovalError, NotFound
from .render import render_cycle, render_log, render_plan, render_status, to_json
from .tools.log_reader import LogFormatError

INSPECTABLE = {
    "sets": "SELECT set_id,session_date,exercise_id,set_no,reps,weight_kg,difficulty,note_flag FROM set_logs WHERE user_id=? ORDER BY session_date,exercise_id,set_no",
    "outcomes": "SELECT exercise_id,session_date,planned_weight,top_weight,reps_json,failed_sets,avg_difficulty,result,status FROM exercise_outcomes WHERE user_id=? ORDER BY session_date,exercise_id",
    "sessions": "SELECT session_date,status,reason FROM sessions WHERE user_id=? ORDER BY session_date",
    "approvals": "SELECT approval_id,subject_type,subject_id,decision,actor,decided_at FROM approvals WHERE user_id=? ORDER BY approval_id",
    "plans": "SELECT plan_id,cycle_id,revision,as_of,blocked,provider,created_at FROM workout_plans WHERE user_id=? ORDER BY plan_id",
    "documents": "SELECT doc_id,kind,filename,substr(sha256,1,12) AS sha,row_count,rejected_rows,injection_flags FROM source_documents WHERE user_id=? ORDER BY doc_id",
    "holds": "SELECT hold_id,scope,session_date,status,excerpt FROM safety_holds WHERE user_id=? ORDER BY hold_id",
    "llm": "SELECT call_id,cycle_id,provider,model,attempt,status,prompt_tokens,completion_tokens,latency_ms FROM llm_calls WHERE user_id=? ORDER BY call_id",
    "cycles": "SELECT cycle_id,cycle_no,as_of,phase,memory_enabled,provider FROM cycles WHERE user_id=? ORDER BY cycle_no",
}


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="SQLite file (default data/liftpilot.db or $LIFTPILOT_DB)")
    common.add_argument("--out", help="output folder for exports (default outputs/)")
    common.add_argument("--provider", choices=["groq", "offline"], help="decision provider (default: groq if GROQ_API_KEY is set, else offline)")
    common.add_argument("--faults", help="simulate tool failures, e.g. plan_writer=3 (testing only)")
    common.add_argument("--json", action="store_true", help="machine-readable output")
    p = argparse.ArgumentParser(prog="python -m liftpilot", description="LiftPilot - a persistent gym-progression agent")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, help_, **kw):
        return sub.add_parser(name, parents=[common], help=help_, **kw)

    add("init-db", "create the database and tables")
    s = add("onboard", "read the profile + exercise catalogue once and propose them as the baseline")
    s.add_argument("--profile", required=True); s.add_argument("--catalogue", required=True)
    s.add_argument("--as-of", help="training-calendar date of the first workout (YYYY-MM-DD)")
    s.add_argument("--approve", action="store_true", help="approve the baseline right away (still recorded as you)")
    s = add("approve", "approve (or --reject) a proposal: --baseline, --plan N, --equipment [N], --profile [N]")
    s.add_argument("--user", required=True)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--baseline", action="store_true"); g.add_argument("--plan", type=int)
    g.add_argument("--equipment", nargs="?", const=-1, type=int); g.add_argument("--profile", nargs="?", const=-1, type=int)
    s.add_argument("--reject", action="store_true"); s.add_argument("--note", default="")
    s.add_argument("--as-of", help="date for the baseline plan")
    s = add("cycle", "submit a new session log and get the next workout proposal")
    s.add_argument("--user", required=True); s.add_argument("--log", required=True)
    s.add_argument("--as-of"); s.add_argument("--no-memory", action="store_true", help="diagnostic: disable memory retrieval")
    s.add_argument("--yes", action="store_true", help="approve the proposal without asking (recorded as scripted_user)")
    s = add("status", "show state, recommended next action, evidence and what needs approval"); s.add_argument("--user", required=True)
    s = add("answer", "answer a question the agent asked"); s.add_argument("--user", required=True)
    s.add_argument("--question", required=True, type=int); s.add_argument("--choice", required=True)
    s = add("resume", "continue an interrupted cycle (also retries a failed export)"); s.add_argument("--user", required=True)
    s.add_argument("--replan", action="store_true", help="make a fresh proposal from current memory")
    s = add("change-equipment", "propose an equipment correction (needs your approval)"); s.add_argument("--user", required=True)
    s.add_argument("--set", dest="set_items", help="comma separated full list"); s.add_argument("--add"); s.add_argument("--remove")
    s.add_argument("--reason", default="")
    s = add("change-profile", "propose a goal / days-per-week correction (needs your approval)"); s.add_argument("--user", required=True)
    s.add_argument("--goal"); s.add_argument("--days", type=int); s.add_argument("--reason", default="")
    s = add("release-hold", "you attest that a professional cleared you; the agent never judges pain")
    s.add_argument("--user", required=True); s.add_argument("--hold", required=True, type=int); s.add_argument("--note", default="")
    s = add("log", "show the timestamped action log (tool calls, memory reads/writes, LLM calls, approvals, errors)")
    s.add_argument("--user", required=True); s.add_argument("-n", type=int, default=40)
    s = add("inspect", "print a saved table"); s.add_argument("--user", required=True)
    s.add_argument("--table", required=True, choices=sorted(INSPECTABLE))
    s = add("history", "profile/equipment versions (current + superseded) and plan history"); s.add_argument("--user", required=True)
    s = add("export", "re-export the current approved plan to Markdown/Excel (manual notes preserved)"); s.add_argument("--user", required=True)
    s = add("erase", "delete ALL data of a user"); s.add_argument("--user", required=True); s.add_argument("--confirm", action="store_true")
    return p


def _settings(args) -> config.Settings:
    s = config.Settings.load()
    changes = {}
    if args.db: changes["db_path"] = type(s.db_path)(args.db)
    if args.out: changes["output_dir"] = type(s.output_dir)(args.out)
    if args.provider: changes["provider"] = args.provider
    return dataclasses.replace(s, **changes)


def _ask(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        faults = FaultInjector(args.faults) if args.faults else FaultInjector.from_env()
        settings = _settings(args)
        agent = Coordinator.create(settings, faults=faults)
        agent.log.log("state", "process.start", user_id=getattr(args, "user", None),
                      detail={"pid": os.getpid(), "cmd": args.cmd, "provider": settings.provider})
        return _run(args, agent, settings)
    except (AgentError, NotFound, ApprovalError, LogFormatError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except ToolError as exc:
        print(f"TOOL FAILURE: {exc}\nState is saved. Fix the cause and run `resume` (or repeat the command); "
              f"repeating is safe, nothing is duplicated.", file=sys.stderr)
        return 3


def _emit(args, text_fn, payload):
    print(to_json(payload) if args.json else text_fn())


def _run(args, agent: Coordinator, settings: config.Settings) -> int:
    cmd = args.cmd
    if settings.provider == "offline" and cmd in ("cycle", "resume", "onboard") and not args.json:
        print("[decision provider: OFFLINE rule-based stand-in (no LLM). Set GROQ_API_KEY for the real model.]")
    if cmd == "init-db":
        print(f"database ready at {settings.db_path}")
        return 0
    if cmd == "onboard":
        res = agent.onboard(args.profile, args.catalogue)
        user = res["user_id"]
        if args.approve:
            res = {**res, "baseline": agent.approve_baseline(user, "user", args.as_of)}
            _emit(args, lambda: f"Baseline approved by you for {user}.\n" + render_cycle(res["baseline"], user), res)
            return 0
        def text():
            p, e = res["pending_profile"], res["pending_equipment"]
            lines = [f"Onboarding read for user '{user}' ({res['status']}). Catalogue: {res.get('catalogue_exercises', '?')} exercises."]
            if p: lines.append(f"PROPOSED profile v{p['version']}: goal={p['goal']}, {p['days_per_week']} days/week, program={','.join(p['program'])}, starting weights={p['starting_weights']}")
            if e: lines.append(f"PROPOSED equipment v{e['version']}: {', '.join(e['items'])}")
            lines.append(f"Nothing is active yet. Approve with: python -m liftpilot approve --user {user} --baseline")
            return "\n".join(lines)
        _emit(args, text, res)
        if (res["pending_profile"] or res["pending_equipment"]) and _ask("Approve this baseline?"):
            r2 = agent.approve_baseline(user, "user", args.as_of)
            print(render_cycle(r2, user))
        return 0
    user = getattr(args, "user", None)
    if cmd == "approve":
        if args.baseline:
            res = agent.approve_baseline(user, "user", args.as_of)
            _emit(args, lambda: f"Baseline {'rejected' if args.reject else 'approved'}.\n" + render_cycle(res, user), res)
        elif args.plan is not None:
            res = agent.approve_plan(user, args.plan, approve=not args.reject, note=args.note)
            def text():
                lines = [f"Plan {args.plan}: {res['status']}"]
                for k, v in (res.get("exports") or {}).items():
                    lines.append(f"  exported {k}: {v['path']} ({v['status']})")
                if res.get("error"):
                    lines.append(f"  export error: {res['error']}\n  {res['hint']}")
                return "\n".join(lines)
            _emit(args, text, res)
            return 3 if res["status"] == "approved_export_failed" else 0
        else:
            kind = "equipment" if args.equipment is not None else "profile"
            sid = args.equipment if args.equipment is not None else args.profile
            res = agent.approve_change(user, kind, None if sid == -1 else sid, approve=not args.reject)
            _emit(args, lambda: f"{kind} change: {res['status']}", res)
        return 0
    if cmd == "cycle":
        res = agent.start_cycle(user, args.log, args.as_of, memory_enabled=not args.no_memory)
        _emit(args, lambda: render_cycle(res, user), res)
        if res["cycle"]["phase"] == "AWAITING_APPROVAL" and res.get("plan"):
            if args.yes or _ask(f"Approve plan #{res['plan']['plan_id']}?"):
                r2 = agent.approve_plan(user, res["plan"]["plan_id"], True, actor="scripted_user" if args.yes else "user")
                print(f"Plan {res['plan']['plan_id']}: {r2['status']}")
                for k, v in (r2.get("exports") or {}).items():
                    print(f"  exported {k}: {v['path']} ({v['status']})")
                if r2["status"] == "approved_export_failed":
                    print(f"  export error: {r2['error']}\n  {r2['hint']}")
                    return 3
        return 0
    if cmd == "status":
        s = agent.snapshot(user)
        _emit(args, lambda: render_status(s), s)
        return 0
    if cmd == "answer":
        res = agent.answer(user, args.question, args.choice)
        _emit(args, lambda: f"Recorded: {res}. Now run: python -m liftpilot resume --user {user}", res)
        return 0
    if cmd == "resume":
        res = agent.resume(user, args.replan)
        if "exports" in res or res.get("status") in ("approved_export_failed", "approved"):
            _emit(args, lambda: f"Export: {res['status']} {res.get('exports', res.get('error', ''))}", res)
            return 3 if res["status"] == "approved_export_failed" else 0
        _emit(args, lambda: render_cycle(res, user), res)
        return 0
    if cmd == "change-equipment":
        res = agent.propose_equipment_change(
            user, set_items=args.set_items.split(",") if args.set_items else None,
            add=args.add.split(",") if args.add else None, remove=args.remove.split(",") if args.remove else None,
            reason=args.reason)
        def text():
            aff = ", ".join(f"{i} ({n})" for i, n in res["affected_exercises"]) or "none"
            return (f"PROPOSED equipment change #{res['equipment_id']}: {', '.join(res['old'])}  ->  {', '.join(res['new'])}\n"
                    f"Exercises in your current plan that would need a swap: {aff}\n"
                    f"The old list stays in history. Approve with: python -m liftpilot approve --user {user} --equipment")
        _emit(args, text, res)
        return 0
    if cmd == "change-profile":
        res = agent.propose_profile_change(user, goal=args.goal, days=args.days, reason=args.reason)
        _emit(args, lambda: f"PROPOSED profile change #{res['profile_id']}: {res['old']} -> {res['new']}. "
                            f"Approve with: python -m liftpilot approve --user {user} --profile", res)
        return 0
    if cmd == "release-hold":
        res = agent.release_hold(user, args.hold, args.note)
        _emit(args, lambda: f"Hold {args.hold}: {res['status']}. I recorded your statement; I did not judge it. "
                            f"The exercise is planned again in your next cycle (or run `resume --replan` if a proposal is still open).", res)
        return 0
    if cmd == "log":
        rows = agent.log.tail(user, args.n)
        _emit(args, lambda: render_log(rows), [dict(r) for r in rows])
        return 0
    if cmd == "inspect":
        rows = [dict(r) for r in agent.db.all(INSPECTABLE[args.table], (user,))]
        if args.json:
            print(to_json(rows))
        else:
            print(f"{args.table} ({len(rows)} rows)")
            for r in rows:
                print("  " + " | ".join(f"{k}={v}" for k, v in r.items()))
        return 0
    if cmd == "history":
        s = agent.snapshot(user)
        def text():
            out = ["PROFILE VERSIONS (current + superseded)"]
            for p in s["profile_history"]:
                out.append(f"  v{p['version']} {p['status']:<10} goal={p['goal']} days={p['days_per_week']} created={p['created_at']} "
                           f"approved={p['approved_at']} superseded={p['superseded_at']} reason={p['change_reason']}")
            out.append("EQUIPMENT VERSIONS (current + superseded)")
            for e in s["equipment_history"]:
                out.append(f"  v{e['version']} {e['status']:<10} items={','.join(e['items'])} approved={e['approved_at']} "
                           f"superseded={e['superseded_at']} reason={e['change_reason']}")
            return "\n".join(out)
        _emit(args, text, s)
        return 0
    if cmd == "export":
        plan = agent.mem.current_plan(user)
        if not plan:
            raise AgentError("no approved plan to export")
        res = agent._export(user, plan["plan_id"], plan["cycle_id"])
        _emit(args, lambda: f"Export: {res['status']} {res.get('exports', res.get('error', ''))}", res)
        return 3 if res["status"] == "approved_export_failed" else 0
    if cmd == "erase":
        if not args.confirm:
            raise AgentError("erase deletes everything for this user; repeat with --confirm")
        n = agent.erase(user)
        print(f"Erased {n} rows and the export folder for '{user}'. Only a hashed tombstone remains.")
        return 0
    return 1
