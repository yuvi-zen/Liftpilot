"""The coordinator: one agent, four tools, a checkpointed decision loop.

    STARTED --ingest--> INGESTED --retrieve+compute--> COMPUTED --LLM decide--> DECIDED --propose-->
        AWAITING_ANSWERS | AWAITING_APPROVAL | BLOCKED_SAFETY
    AWAITING_APPROVAL --user approves--> APPROVED_EXPORT_PENDING --export--> DONE      (or REJECTED)

Responsibilities are split on purpose:
  deterministic code  - parsing, arithmetic, the allowed-action envelope, validation, permissions, writes
  LLM                 - choosing ONE allowed action per exercise (and a swap target) from the evidence
  user                - approving anything that becomes the plan, changes profile/equipment, or releases a hold
Every phase writes a bounded checkpoint, so a crash or a failed tool leaves a resumable state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import config
from .actionlog import ActionLog, FaultInjector, ToolError, ToolRegistry, TransientToolError
from .db import Database
from .llm import DecisionEngine, make_provider
from .memory import ApprovalError, MemoryStore, NotFound
from .safety import safety_message
from .splits import assign_days
from .tools import calculator as calc
from .tools.log_reader import LogFormatError, ParsedLog, read_catalogue, read_log, read_profile
from .tools.plan_writer import PlanWriter
from .util import clean_text, jdumps

OPEN_PHASES = {"STARTED", "INGESTED", "COMPUTED", "DECIDED", "AWAITING_ANSWERS", "AWAITING_APPROVAL",
               "APPROVED_EXPORT_PENDING"}
CONFLICT_CODES = ("IMPLAUSIBLE_WEIGHT", "CONTRADICTORY_RATING", "SET_CONFLICT")


class AgentError(Exception):
    """A refusal or precondition failure that is explained to the user (not a crash)."""


@dataclass
class ExEval:
    exercise_id: str
    name: str
    signals: calc.Signals
    allowed: list[str]
    reason: str
    weights: dict
    candidates: list[dict]
    evidence: list[dict]
    packet: dict
    needs_llm: bool
    plan_item: dict | None
    override: str | None = None


@dataclass
class Evaluation:
    items: dict[str, ExEval] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    user_ctx: dict = field(default_factory=dict)
    profile_id: int | None = None
    equipment_id: int | None = None
    catalogue: dict = field(default_factory=dict)

    @property
    def llm_scope(self) -> dict[str, dict]:
        return {e: self.items[e].packet for e in self.order if self.items[e].needs_llm}


def _fmt_outcome(o: dict) -> str:
    reps = "/".join(str(r) for r in o["reps"])
    target = o["target_reps"] if o.get("target_reps") else "?"
    return (f"{o['session_date']}: {o['top_weight']:g} kg, reps {reps} (target {target}), "
            f"difficulty {o['avg_difficulty']:g}/5 -> {o['result']}")


class Coordinator:
    def __init__(self, db: Database, memory: MemoryStore, log: ActionLog, tools: ToolRegistry,
                 engine: DecisionEngine, writer: PlanWriter, provider_name: str):
        self.db, self.mem, self.log, self.tools = db, memory, log, tools
        self.engine, self.writer, self.provider_name = engine, writer, provider_name

    @classmethod
    def create(cls, settings: config.Settings | None = None, provider=None, faults: FaultInjector | None = None,
               backoff_s: float = 0.0) -> "Coordinator":
        settings = settings or config.Settings.load()
        faults = faults or FaultInjector.from_env()
        db = Database(settings.db_path)
        db.init_schema()
        log = ActionLog(db)
        mem = MemoryStore(db, log, faults)
        provider = provider or make_provider(settings)
        tools = ToolRegistry(log, faults, max_attempts=2, backoff_s=backoff_s)
        engine = DecisionEngine(provider, db, log, faults)
        writer = PlanWriter(db, mem, log, settings.output_dir, faults)
        return cls(db, mem, log, tools, engine, writer, provider.name)

    # =============================================================================================
    # Onboarding and approvals of the baseline
    # =============================================================================================
    def onboard(self, profile_path: str, catalogue_path: str) -> dict:
        """Read the profile + catalogue once and PROPOSE them as the baseline. Nothing is active until approved."""
        prof, psha, psize, pname = self.tools.call("log_reader", "read_profile", lambda: read_profile(profile_path))
        rows, csha, csize, cname, crej = self.tools.call("log_reader", "read_catalogue",
                                                         lambda: read_catalogue(catalogue_path), user_id=prof.user_id)
        user = prof.user_id
        known = {r.exercise_id for r in rows}
        missing = [e for e in prof.program if e not in known]
        if missing:
            raise AgentError(f"profile program uses exercises that are not in the catalogue: {missing}")
        created = self.mem.ensure_user(user, prof.display_name)
        pdoc, pnew = self.mem.register_source(user, "profile", pname, psha, psize, rows=1)
        cdoc, cnew = self.mem.register_source(user, "catalogue", cname, csha, csize, rows=len(rows), rejected=crej)
        already = self.db.one("SELECT 1 FROM profile_versions WHERE user_id=? AND source_doc_id=?", (user, pdoc))
        if already:
            self.log.log("state", "onboard.duplicate", status="skipped_duplicate", user_id=user,
                         detail={"profile_sha": psha[:12]})
            return {"status": "already_onboarded", "user_id": user, **self._baseline_summary(user)}
        self.mem.import_catalogue(user, rows, cdoc)
        current = self.mem.current_profile(user)
        reason = "initial onboarding" if not current else "re-imported profile file"
        self.mem.propose_profile(user, goal=prof.goal, days=prof.days_per_week, units=prof.units,
                                 program=prof.program, starting_weights=prof.starting_weights_kg, doc_id=pdoc,
                                 reason=reason, split=prof.split)
        self.mem.propose_equipment(user, items=prof.equipment, doc_id=pdoc, reason=reason)
        return {"status": "proposed", "user_id": user, "created_user": created,
                "catalogue_exercises": len(rows), "catalogue_rejected": crej, **self._baseline_summary(user)}

    def _baseline_summary(self, user: str) -> dict:
        return {"pending_profile": self.mem.pending_profile(user), "pending_equipment": self.mem.pending_equipment(user)}

    def approve_baseline(self, user: str, actor: str = "user", as_of: str | None = None) -> dict:
        """The user approves the proposed profile + equipment; the agent then proposes the first workout (cycle 0)."""
        prof, equip = self.mem.pending_profile(user), self.mem.pending_equipment(user)
        if not prof and not equip and self.mem.current_profile(user):
            cyc = self.mem.latest_cycle(user)
            return {"status": "already_approved", "cycle": cyc}
        if not prof or not equip:
            raise AgentError("nothing pending to approve; run onboard first")
        self.mem.decide(user, "profile", prof["profile_id"], "approved", actor, "baseline")
        self.mem.decide(user, "equipment", equip["equipment_id"], "approved", actor, "baseline")
        return self.propose_baseline_plan(user, as_of or date.today().isoformat())

    def propose_baseline_plan(self, user: str, as_of: str) -> dict:
        existing = self.db.one("SELECT cycle_id FROM cycles WHERE user_id=? AND cycle_no=0", (user,))
        if existing:
            return self.cycle_result(user, existing["cycle_id"])
        profile, equip = self.mem.current_profile(user), self.mem.current_equipment(user)
        cat = self.mem.catalogue(user)
        cid = self.mem.new_cycle(user, 0, as_of, None, True, self.provider_name)
        items = []
        for pos, eid in enumerate(profile["program"], start=1):
            c = cat[eid]
            ok = all(e in equip["items"] for e in c["equipment"])
            weight = profile["starting_weights"].get(eid)
            ev = [{"ref": f"P:v{profile['version']}", "text": f"profile v{profile['version']} starting weight for {eid} = {weight:g} kg",
                   "cited": True}]
            if ok:
                items.append({"exercise_id": eid, "exercise_name": c["name"], "action": "baseline",
                              "source": "deterministic", "sets": c["default_sets"], "target_reps": c["default_reps"],
                              "weight_kg": weight, "rationale": "Approved starting weight from your profile; no history yet.",
                              "evidence": ev, "flags": []})
            else:
                items.append({"exercise_id": eid, "exercise_name": c["name"], "action": "withheld",
                              "source": "deterministic", "sets": None, "target_reps": None, "weight_kg": None,
                              "rationale": "Required equipment is not in the approved equipment list.",
                              "evidence": ev, "flags": ["equipment_unavailable"]})
        items = assign_days(items, cat, profile.get("split"), profile["days_per_week"])
        blocked = all(i["action"] == "withheld" for i in items)
        plan_id, _ = self.mem.save_plan(user, cid, as_of, items, self.provider_name, blocked, profile["profile_id"],
                                        equip["equipment_id"])
        self.mem.checkpoint(user, cid, "AWAITING_APPROVAL", {"kind": "baseline", "plan_id": plan_id})
        return self.cycle_result(user, cid)

    # =============================================================================================
    # Starting and advancing a review cycle
    # =============================================================================================
    def start_cycle(self, user: str, log_path: str, as_of: str | None = None, memory_enabled: bool = True) -> dict:
        if not self.mem.user_exists(user):
            raise AgentError(f"unknown user '{user}'. Run onboard first.")
        if not self.mem.current_profile(user) or not self.mem.current_equipment(user):
            raise AgentError("the baseline is not approved yet (approve the proposed profile and equipment first)")
        if not self.mem.current_plan(user):
            raise AgentError("no approved plan yet: approve the baseline workout before submitting a log")
        last = self.mem.latest_cycle(user)
        parsed = self.tools.call("log_reader", "read_log", lambda: read_log(log_path), user_id=user,
                                 detail={"file": Path(log_path).name})
        doc_id, is_new = self.mem.register_source(user, "log", parsed.filename, parsed.sha256, parsed.byte_size,
                                                  rows=len(parsed.rows), rejected=len(parsed.rejected),
                                                  injection_flags=parsed.injection_flags)
        if not is_new:
            cyc = self.mem.cycle_for_doc(user, doc_id)
            self.log.log("state", "cycle.duplicate_log", status="skipped_duplicate", user_id=user,
                         idempotency_key=f"log:{parsed.sha256}", detail={"file": parsed.filename})
            if cyc:
                res = self.cycle_result(user, cyc["cycle_id"])
                res["status"] = "already_processed"
                return res
        elif last and last["phase"] in OPEN_PHASES:
            raise AgentError(f"cycle {last['cycle_no']} is still open (phase {last['phase']}). Approve/reject its plan, "
                             f"answer its questions or run `resume` first.")
        as_of = as_of or max((r.date for r in parsed.rows), default=date.today().isoformat())
        cycle_no = self.mem.next_cycle_no(user)
        cid = self.mem.new_cycle(user, cycle_no, as_of, doc_id, memory_enabled, self.provider_name)
        self.mem.checkpoint(user, cid, "STARTED", {"log_path": str(log_path), "memory_enabled": memory_enabled})
        return self.advance(user, cid, parsed)

    def advance(self, user: str, cycle_id: int, parsed: ParsedLog | None = None) -> dict:
        while True:
            cyc = self.mem.get_cycle(user, cycle_id)
            phase = cyc["phase"]
            if phase == "STARTED":
                self._phase_ingest(cyc, parsed)
            elif phase == "INGESTED":
                self._phase_compute(cyc)
            elif phase == "COMPUTED":
                self._phase_decide(cyc)
            elif phase == "DECIDED":
                self._phase_propose(cyc)
            else:
                break
        return self.cycle_result(user, cycle_id)

    # ---------------------------------------------------------------------------------- ingest ------
    def _phase_ingest(self, cyc: dict, parsed: ParsedLog | None) -> None:
        user, cid, state = cyc["user_id"], cyc["cycle_id"], cyc["state"]
        if parsed is None:
            parsed = self.tools.call("log_reader", "read_log", lambda: read_log(state["log_path"]),
                                     user_id=user, cycle_id=cid)
        as_of = cyc["as_of"]
        catalogue = self.mem.catalogue(user, cid)
        keep, rejected = [], list(parsed.rejected)
        for r in parsed.rows:
            if r.date > as_of:
                rejected.append({"line": r.line, "reason": "date is after the review date"})
            elif r.status == "done" and r.exercise_id not in catalogue:
                rejected.append({"line": r.line, "reason": f"unknown exercise_id {r.exercise_id}"})
            else:
                keep.append(r)
        parsed.rows, parsed.rejected = keep, rejected
        doc_id = cyc["source_doc_id"]
        res = self.tools.call("memory", "ingest_log", lambda: self.mem.ingest_log(user, parsed, doc_id),
                              user_id=user, cycle_id=cid, idempotency_key=f"log:{doc_id}")
        # --- safety: pain / injury is routed to a hold, never to the training logic or the LLM
        pain_scopes, hold_ids = set(), []
        for r in parsed.rows:
            if r.note_flag == "pain":
                scope = r.exercise_id if (r.exercise_id and r.exercise_id in catalogue) else "*"
                pain_scopes.add(scope)
                hold_ids.append(self.mem.create_hold(user, scope, clean_text(r.note, 80), r.date, doc_id))
        if parsed.injection_flags:
            self.log.log("safety", "untrusted_instruction_flagged", status="blocked", user_id=user, cycle_id=cid,
                         detail={"flagged_rows": parsed.injection_flags,
                                 "effect": "notes stored as data and withheld from the LLM; no permission changed"})
        # --- outcomes (deterministic): compare each performed exercise with the approved plan targets
        targets, plan_id = self.mem.plan_targets(user)
        question_ids, quarantined = [], 0
        current_sets: dict[str, dict] = {}
        for d in res.done_dates:
            for eid in self.mem.exercises_in_session(user, d):
                sets = self.mem.sets_for(user, eid, d)
                reps, weights, diffs = [s["reps"] for s in sets], [s["weight_kg"] for s in sets], [s["difficulty"] for s in sets]
                t = targets.get(eid)
                out = calc.classify_outcome(reps, weights, diffs, t["planned_sets"] if t else None,
                                            t["target_reps"] if t else None)
                if t is None:
                    out["result"] = "unplanned"
                codes = calc.detect_conflicts(out, t["planned_weight"] if t else None)
                rec = {**out, "exercise_id": eid, "session_date": d, "plan_id": plan_id, "reps": reps,
                       "planned_sets": t["planned_sets"] if t else None, "target_reps": t["target_reps"] if t else None,
                       "planned_weight": t["planned_weight"] if t else None, "source_doc_id": doc_id,
                       "status": "quarantined" if codes else "valid"}
                self.mem.insert_outcome(user, rec)
                current_sets.setdefault(eid, {})[d] = {"reps": reps, "weights": weights, "diffs": diffs}
                for code in codes:
                    quarantined += 1
                    name = catalogue[eid]["name"]
                    if code == "IMPLAUSIBLE_WEIGHT":
                        text = (f"{name} on {d} was logged at {out['top_weight']:g} kg but the approved plan said "
                                f"{t['planned_weight']:g} kg (more than {int(config.IMPLAUSIBLE_WEIGHT_RATIO * 100)}% "
                                f"different). Is the logged weight right?")
                    else:
                        text = (f"{name} on {d}: reps {'/'.join(map(str, reps))} missed the target of "
                                f"{t['target_reps']} but difficulty was rated {out['avg_difficulty']:g}/5 (easy). "
                                f"Which is right?")
                    question_ids.append(self.mem.add_question(
                        user, cid, eid, code, text, ["accept_logged", "discard_these_sets"],
                        {"exercise_id": eid, "date": d, "top_weight": out["top_weight"]}))
            for eid, t in targets.items():
                if not self.db.one("SELECT 1 FROM exercise_outcomes WHERE user_id=? AND exercise_id=? AND session_date=?",
                                   (user, eid, d)):
                    self.mem.insert_outcome(user, {
                        "exercise_id": eid, "session_date": d, "plan_id": plan_id, "planned_sets": t["planned_sets"],
                        "target_reps": t["target_reps"], "planned_weight": t["planned_weight"], "top_weight": 0.0,
                        "sets_completed": 0, "reps": [], "failed_sets": 0, "avg_difficulty": 0.0, "volume_kg": 0.0,
                        "e1rm_kg": 0.0, "result": "not_performed", "source_doc_id": doc_id})
        # --- same set logged twice with different values: never overwrite, ask
        grouped: dict[tuple, list] = {}
        for m in res.mismatches:
            grouped.setdefault((m["exercise_id"], m["date"]), []).append(m)
        for ic in parsed.intra_conflicts:
            grouped.setdefault((ic["exercise_id"], ic["date"]), [])
        for (eid, d), ms in grouped.items():
            name = catalogue[eid]["name"] if eid in catalogue else eid
            text = (f"{name} on {d}: the same set was recorded with two different values "
                    f"({'; '.join(self._mismatch_text(m) for m in ms[:3]) or 'inside this file'}). Which is right?")
            question_ids.append(self.mem.add_question(user, cid, eid, f"SET_CONFLICT:{d}", text,
                                                      ["keep_first", "use_second"], {"exercise_id": eid, "date": d,
                                                                                    "sets": ms[:6]}))
        notes_by_ex: dict[str, str] = {}
        for r in parsed.rows:
            if r.status == "done" and r.note and r.note_flag == "" and r.exercise_id not in notes_by_ex:
                notes_by_ex[r.exercise_id] = r.note
        new_state = {**state, "ingest": {"new_sets": res.new_sets, "duplicate_sets": res.duplicate_sets,
                                         "mismatches": len(res.mismatches), "new_missed": res.new_missed,
                                         "rejected_rows": len(rejected), "injection_flags": parsed.injection_flags,
                                         "done_dates": res.done_dates, "quarantined": quarantined},
                     "pain_scopes": sorted(pain_scopes), "holds": hold_ids, "questions": question_ids,
                     "notes": notes_by_ex, "current_sets": current_sets, "log_exercises": sorted(current_sets)}
        self.mem.checkpoint(user, cid, "INGESTED", new_state)

    @staticmethod
    def _mismatch_text(m: dict) -> str:
        return (f"set {m['set_no']}: stored {m['stored']['reps']} reps @ {m['stored']['weight_kg']:g} kg vs "
                f"new {m['new']['reps']} reps @ {m['new']['weight_kg']:g} kg")

    # ---------------------------------------------------------------------------------- compute ------
    def _phase_compute(self, cyc: dict) -> None:
        user, cid = cyc["user_id"], cyc["cycle_id"]
        ev = self.tools.call("calculator", "compute", lambda: self._evaluate(cyc), user_id=user, cycle_id=cid,
                             detail={"memory_enabled": bool(cyc["memory_enabled"])})
        summary = {eid: ev.items[eid].allowed for eid in ev.order}
        state = {**cyc["state"], "allowed": summary, "llm_scope": list(ev.llm_scope)}
        self.log.log("decision", "policy.allowed_actions", user_id=user, cycle_id=cid, detail=summary)
        self.mem.checkpoint(user, cid, "COMPUTED", state)

    def _evaluate(self, cyc: dict) -> Evaluation:
        """Retrieve memory, run the calculator, and build one evidence packet per exercise."""
        user, cid, state = cyc["user_id"], cyc["cycle_id"], cyc["state"]
        enabled = bool(cyc["memory_enabled"])
        as_of = date.fromisoformat(cyc["as_of"])
        cat = self.mem.catalogue(user, cid)
        pain_now = set(state.get("pain_scopes", []))
        overrides = state.get("overrides", {})
        ev = Evaluation(catalogue=cat)
        if enabled:
            profile, equip = self.mem.current_profile(user, cid), self.mem.current_equipment(user, cid)
            plan = self.mem.current_plan(user, cid)
            program = [i["exercise_id"] for i in plan["items"]] if plan else list(profile["program"])
            plan_items = {i["exercise_id"]: i for i in plan["items"]} if plan else {}
            holds = self.mem.open_holds(user, cid)
            missed_all = [m["session_date"] for m in self.mem.missed_sessions(user, cid)]
            open_q = self.mem.questions(user, cid, status="open")
            equipment_items = set(equip["items"])
            ev.profile_id, ev.equipment_id = profile["profile_id"], equip["equipment_id"]
            rejected_actions = self._rejected_actions(user, cid)
        else:
            profile = equip = plan = None
            program = [e for e in state.get("log_exercises", []) if e in cat]
            plan_items, holds, missed_all, open_q, equipment_items, rejected_actions = {}, [], [], [], None, {}
        ev.order = [e for e in program if e in cat]
        ev.user_ctx = {"goal": profile["goal"] if profile else None,
                       "days_per_week": profile["days_per_week"] if profile else None, "as_of": cyc["as_of"],
                       "equipment": sorted(equipment_items) if equipment_items is not None else None,
                       "memory_enabled": enabled}
        for eid in ev.order:
            c = cat[eid]
            pi = plan_items.get(eid)
            available = True if equipment_items is None else all(e in equipment_items for e in c["equipment"])
            held = ("*" in pain_now or eid in pain_now or
                    any(h["scope"] in ("*", eid) for h in holds))
            conflicts = sorted({q["code"].split(":")[0] for q in open_q
                                if q["exercise_id"] == eid and q["code"].split(":")[0] in CONFLICT_CODES})
            history = self.mem.history(user, eid, 6, cid) if enabled else self._history_from_state(state, eid)
            last_np = False
            if enabled:
                latest = self.mem.latest_outcome_any(user, eid)
                last_np = bool(latest and latest["result"] == "not_performed")
            start_w = (profile["starting_weights"].get(eid) if profile else None)
            ref = history[0]["top_weight"] if history else ((pi or {}).get("weight_kg") or start_w or 0.0)
            sig = calc.compute_signals(exercise_id=eid, name=c["name"], increment=c["increment_kg"], history=history,
                                       as_of=as_of, missed_dates=missed_all, available=available, held=held,
                                       conflicts=conflicts, reference_weight=ref, last_not_performed=last_np,
                                       rejected_actions=rejected_actions.get(eid, []))
            cands = self._swap_candidates(cat, c, program, equipment_items, pain_now, holds, sig, pi)
            allowed, reason = calc.allowed_actions(sig, len(cands))
            if sig.rejected_actions:
                narrowed = [a for a in allowed if a not in sig.rejected_actions]
                if narrowed:
                    allowed, reason = narrowed, reason + f" (you rejected '{', '.join(sig.rejected_actions)}' last time)"
            weights = calc.candidate_weights(sig, (pi or {}).get("weight_kg"))
            override = overrides.get(eid)
            evidence = self._evidence(user, cid, eid, c, history, sig, missed_all, equip, holds, open_q, enabled, pain_now)
            needs_llm = (len(allowed) > 1 or (allowed == ["swap"] and len(cands) > 1)) and not override
            if override and override not in allowed:
                override = None
            packet = {"exercise_id": eid, "name": c["name"], "allowed_actions": allowed, "allowed_reason": reason,
                      "swap_candidates": [{k: x[k] for k in ("exercise_id", "name", "muscle_group", "equipment", "rank")}
                                          for x in cands],
                      "signals": self._signal_summary(sig), "evidence": [{"ref": e["ref"], "text": e["text"]} for e in evidence],
                      "untrusted_note": state.get("notes", {}).get(eid)}
            ev.items[eid] = ExEval(eid, c["name"], sig, allowed, reason, weights, cands, evidence, packet, needs_llm,
                                   pi, override)
        return ev

    def _history_from_state(self, state: dict, eid: str) -> list[dict]:
        """Memory disabled: the ONLY evidence is the sets of the log being processed (no stored targets)."""
        out = []
        for d, s in sorted(state.get("current_sets", {}).get(eid, {}).items(), reverse=True):
            o = calc.classify_outcome(s["reps"], s["weights"], s["diffs"], None, None)
            out.append({**o, "exercise_id": eid, "session_date": d, "reps": s["reps"], "target_reps": None})
        return out

    def _rejected_actions(self, user: str, cycle_id: int) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for p in self.mem.plans_for_cycle(user, cycle_id):
            if p["decision"] == "rejected":
                for it in p["items"]:
                    out.setdefault(it["exercise_id"], []).append(it["action"])
        return out

    def _swap_candidates(self, cat, src, program, equipment_items, pain_now, holds, sig, pi) -> list[dict]:
        held = set(pain_now) | {h["scope"] for h in holds}
        ref = sig.last_success_weight or (sig.last["top_weight"] if sig.last else None) or \
            (pi or {}).get("weight_kg") or sig.reference_weight or src["increment_kg"]
        out = []
        for eid, c in cat.items():
            if eid == src["exercise_id"] or eid in program or c["movement_pattern"] != src["movement_pattern"]:
                continue
            if equipment_items is not None and not all(e in equipment_items for e in c["equipment"]):
                continue
            if eid in held or "*" in held:
                continue
            out.append({"exercise_id": eid, "name": c["name"], "muscle_group": c["muscle_group"],
                        "load_ratio": c["load_ratio"], "equipment": ",".join(c["equipment"]),
                        "default_sets": c["default_sets"], "default_reps": c["default_reps"],
                        "start_weight": calc.swap_start_weight(ref, src["load_ratio"], c["load_ratio"], c["increment_kg"])})
        return calc.rank_swap_candidates(src, out)

    @staticmethod
    def _signal_summary(s: calc.Signals) -> dict:
        last = s.last or {}
        return {"last_result": last.get("result"), "last_failed_sets": last.get("failed_sets", 0),
                "last_avg_difficulty": last.get("avg_difficulty", 0), "consecutive_failures": s.consecutive_failures,
                "consecutive_successes": s.consecutive_successes, "failure_in_window": s.failure_in_window,
                "missed_since_last": s.missed_since_last, "layoff": s.layoff, "days_since_last": s.days_since_last,
                "last_not_performed": s.last_not_performed, "result_known": s.result_known,
                "equipment_available": s.available}

    def _evidence(self, user, cid, eid, c, history, sig, missed_all, equip, holds, open_q, enabled, pain_now) -> list[dict]:
        ev = [{"ref": f"S:{eid}:{o['session_date']}", "text": _fmt_outcome(o)} for o in history[:config.HISTORY_WINDOW]]
        if sig.last_failed:
            f = sig.last_failed
            ev.append({"ref": f"F:{eid}:{f['session_date']}",
                       "text": f"failed lift on {f['session_date']} at {f['top_weight']:g} kg (reps {'/'.join(map(str, f['reps']))})"})
        window = history[:config.HISTORY_WINDOW]
        if enabled and window:
            oldest = window[-1]["session_date"]
            for d in [m for m in missed_all if m >= oldest][-3:]:
                ev.append({"ref": f"M:{d}", "text": f"planned session on {d} was missed"})
        elif enabled and missed_all:
            ev.append({"ref": f"M:{missed_all[-1]}", "text": f"planned session on {missed_all[-1]} was missed"})
        if enabled:
            for d in self.mem.prior_decisions(user, eid, 2, cid):
                wt = f" to {d['weight_kg']:g} kg" if d["weight_kg"] is not None else ""
                ev.append({"ref": f"D:{eid}:{d['cycle_no']}", "text": f"cycle {d['cycle_no']} plan (approved): {d['action']}{wt}"})
        if not sig.available and equip:
            ev.append({"ref": f"E:v{equip['version']}", "text": f"approved equipment v{equip['version']} lacks: "
                       f"{', '.join(e for e in c['equipment'] if e not in equip['items'])} (needed for {c['name']})"})
        for h in holds:
            if h["scope"] in ("*", eid):
                ev.append({"ref": f"H:{h['hold_id']}", "text": f"open safety hold #{h['hold_id']} from {h['session_date']}"})
        for q in open_q:
            if q["exercise_id"] == eid:
                ev.append({"ref": f"C:{q['question_id']}", "text": q["question"]})
        if not ev:
            ev.append({"ref": f"P:{eid}", "text": f"no completed session yet for {c['name']}"})
        return ev

    # ---------------------------------------------------------------------------------- decide -------
    def _phase_decide(self, cyc: dict) -> None:
        user, cid = cyc["user_id"], cyc["cycle_id"]
        ev = self._evaluate(cyc)
        scope = ev.llm_scope
        decisions, sources, meta = self.engine.decide(user_id=user, cycle_id=cid, user_ctx=ev.user_ctx, packets=scope)
        stored = {}
        for eid in ev.order:
            e = ev.items[eid]
            if eid in decisions:
                d = decisions[eid]
                stored[eid] = {"action": d.action, "swap_to": d.swap_to, "source": sources[eid],
                               "rationale": d.rationale, "refs": d.evidence_refs}
            elif not e.allowed:
                stored[eid] = {"action": "withheld", "swap_to": None, "source": "deterministic",
                               "rationale": e.reason, "refs": self._det_refs(e)}
            else:
                action = e.override or e.allowed[0]
                why = (f"You answered the clarifying question, so the weight is {'held' if action == 'repeat' else 'lowered'}."
                       if e.override else e.reason)
                stored[eid] = {"action": action, "swap_to": e.candidates[0]["exercise_id"] if action == "swap" else None,
                               "source": "deterministic", "rationale": why[:300], "refs": self._det_refs(e)}
            self.log.log("decision", "exercise.action", user_id=user, cycle_id=cid,
                         detail={"exercise": eid, "action": stored[eid]["action"], "source": stored[eid]["source"],
                                 "allowed": e.allowed})
        state = {**cyc["state"], "decisions": stored, "llm_meta": meta}
        self.mem.checkpoint(user, cid, "DECIDED", state)

    @staticmethod
    def _det_refs(e: "ExEval") -> list[str]:
        """Evidence cited by a deterministic decision: the newest session plus any equipment/hold/conflict evidence."""
        refs = [x["ref"] for x in e.evidence if x["ref"].startswith(("S:", "P:"))][:1]
        refs += [x["ref"] for x in e.evidence if x["ref"].startswith(("E:", "H:", "C:", "F:", "M:"))]
        return refs or [e.evidence[0]["ref"]]

    # ---------------------------------------------------------------------------------- propose ------
    def _phase_propose(self, cyc: dict) -> None:
        user, cid, state = cyc["user_id"], cyc["cycle_id"], cyc["state"]
        ev = self._evaluate(cyc)
        decisions = state["decisions"]
        items, new_questions = [], []
        for eid in ev.order:
            e, d = ev.items[eid], decisions[eid]
            cat = ev.catalogue[eid]
            pi = e.plan_item or {}
            sets = pi.get("sets") or cat["default_sets"]
            reps = pi.get("target_reps") or cat["default_reps"]
            action, exercise_id, name, swapped_from, flags = d["action"], eid, e.name, None, []
            weight: float | None
            if action in ("progress", "repeat", "deload"):
                weight = e.weights[action]
            elif action == "swap":
                cand = next((c for c in e.candidates if c["exercise_id"] == d["swap_to"]), e.candidates[0])
                exercise_id, name, swapped_from, weight = cand["exercise_id"], cand["name"], eid, cand["start_weight"]
                sets, reps = cand["default_sets"], cand["default_reps"]
                flags.append("new_exercise_estimate")
            else:                                    # ask | withheld
                weight, sets, reps = None, None, None
                flags.append("needs_answer" if action == "ask" else
                             ("safety_hold" if e.signals.held else "no_replacement"))
            if action == "withheld" and e.signals.held:
                hold = next((h for h in self.mem.open_holds(user, cid) if h["scope"] in ("*", eid)), None)
                hid = hold["hold_id"] if hold else (state.get("holds") or [0])[0]
                excerpt = hold["excerpt"] if hold else ""
                d["rationale"] = safety_message(user, hid, "*" if (hold and hold["scope"] == "*") else eid, excerpt)
                d["refs"] = [f"H:{hid}"]
                if not any(x["ref"] == f"H:{hid}" for x in e.evidence):
                    e.evidence.append({"ref": f"H:{hid}", "text": f"open safety hold #{hid}"})
            cited = set(d["refs"])
            evidence = [{**x, "cited": x["ref"] in cited} for x in e.evidence]
            if action == "ask":
                q = next((q for q in self.mem.questions(user, cid, status="open") if q["exercise_id"] == eid), None)
                if q is None:                       # soft ambiguity chosen by the model: create the question now
                    last = e.signals.last or {}
                    text = (f"{e.name} on {last.get('session_date')}: one set was a rep short but you rated it "
                            f"{last.get('avg_difficulty')}/5 (easy). Hold the weight or lower it?")
                    qid = self.mem.add_question(user, cid, eid, "AMBIGUOUS_MISS", text, ["hold_weight", "lower_weight"],
                                                {"exercise_id": eid})
                    new_questions.append(qid)
            items.append({"exercise_id": exercise_id, "exercise_name": name, "action": action, "source": d["source"],
                          "sets": sets, "target_reps": reps, "weight_kg": weight, "swapped_from": swapped_from,
                          "rationale": d["rationale"], "evidence": evidence, "flags": flags})
        profile_row = self.mem.current_profile(user, cid)
        items = assign_days(items, self.mem.catalogue(user),
                            profile_row.get("split") if profile_row else "auto",
                            profile_row["days_per_week"] if profile_row else 3)
        blocked = bool(items) and all(i["action"] == "withheld" for i in items)
        plan_id, created = self.mem.save_plan(user, cid, cyc["as_of"], items, self.provider_name, blocked,
                                              ev.profile_id, ev.equipment_id)
        open_q = self.mem.questions(user, cid, status="open")
        phase = "AWAITING_ANSWERS" if open_q else ("BLOCKED_SAFETY" if blocked else "AWAITING_APPROVAL")
        self.mem.checkpoint(user, cid, phase, {**state, "plan_id": plan_id}, completed=(phase == "BLOCKED_SAFETY"))

    # =============================================================================================
    # Human decisions
    # =============================================================================================
    def approve_plan(self, user: str, plan_id: int, approve: bool = True, actor: str = "user", note: str = "") -> dict:
        plan = self.mem.get_plan(user, plan_id)
        cyc = self.mem.get_cycle(user, plan["cycle_id"])
        latest = self.mem.latest_plan_for_cycle(user, cyc["cycle_id"])
        if plan["decision"] is not None:
            res = self.mem.decide(user, "plan", plan_id, "approved" if approve else "rejected", actor, note)
            return {"status": "already_decided", "decision": res["decision"], "cycle": cyc}
        if latest["plan_id"] != plan_id:
            raise AgentError(f"plan {plan_id} is an old revision; the current proposal is plan {latest['plan_id']}")
        if cyc["phase"] != "AWAITING_APPROVAL":
            hint = " (open questions must be answered first: see `liftpilot status`)" if cyc["phase"] == "AWAITING_ANSWERS" else ""
            raise AgentError(f"plan {plan_id} cannot be approved while its cycle is in phase {cyc['phase']}{hint}")
        if approve:
            if any(i["action"] == "ask" for i in plan["items"]):
                raise AgentError("this plan still contains questions; answer them first")
            if plan["profile_version_id"] != (self.mem.current_profile(user) or {}).get("profile_id") or \
               plan["equipment_id"] != (self.mem.current_equipment(user) or {}).get("equipment_id"):
                raise AgentError("this plan is stale: your profile or equipment changed after it was made. "
                                 "Run `resume --replan` to get a fresh proposal.")
        self.mem.decide(user, "plan", plan_id, "approved" if approve else "rejected", actor, note)
        if not approve:
            self.mem.checkpoint(user, cyc["cycle_id"], "REJECTED", completed=True)
            return {"status": "rejected", "cycle": self.mem.get_cycle(user, cyc["cycle_id"])}
        self.mem.checkpoint(user, cyc["cycle_id"], "APPROVED_EXPORT_PENDING")
        return self._export(user, plan_id, cyc["cycle_id"])

    def _export(self, user: str, plan_id: int, cycle_id: int) -> dict:
        try:
            exports = self.tools.call("plan_writer", "export", lambda: self.writer.export(user, plan_id),
                                      user_id=user, cycle_id=cycle_id, idempotency_key=f"export:{plan_id}")
        except ToolError as exc:
            return {"status": "approved_export_failed", "error": str(exc), "plan_id": plan_id,
                    "cycle": self.mem.get_cycle(user, cycle_id),
                    "hint": "The approval is saved. Fix the cause and run `resume` to retry the export."}
        self.mem.checkpoint(user, cycle_id, "DONE", completed=True)
        return {"status": "approved", "exports": exports, "plan_id": plan_id, "cycle": self.mem.get_cycle(user, cycle_id)}

    def answer(self, user: str, question_id: int, choice: str) -> dict:
        res = self.mem.answer_question(user, question_id, choice)
        if res["already"]:
            return {"status": "already_answered", "answer": res["answer"]}
        code, det = res["code"], res["detail"]
        ex, d = det.get("exercise_id"), det.get("date")
        if code in ("IMPLAUSIBLE_WEIGHT", "CONTRADICTORY_RATING"):
            self.mem.set_outcome_status(user, ex, d, "valid" if choice == "accept_logged" else "discarded")
        elif code.startswith("SET_CONFLICT") and choice == "use_second":
            for m in det.get("sets", []):
                self.mem.replace_set(user, m["set_id"], m["new"]["reps"], m["new"]["weight_kg"], m["new"]["difficulty"])
            self._recompute_outcome(user, ex, d)
        elif code == "AMBIGUOUS_MISS":
            cyc = self.mem.get_cycle(user, res["cycle_id"])
            overrides = {**cyc["state"].get("overrides", {}), ex: "repeat" if choice == "hold_weight" else "deload"}
            self.mem.checkpoint(user, cyc["cycle_id"], cyc["phase"], {**cyc["state"], "overrides": overrides})
        self.log.log("decision", "question.applied", user_id=user, actor="user",
                     detail={"question_id": question_id, "code": code, "answer": choice})
        return {"status": "answered", "code": code, "answer": choice}

    def _recompute_outcome(self, user: str, ex: str, d: str) -> None:
        old = self.db.one("SELECT * FROM exercise_outcomes WHERE user_id=? AND exercise_id=? AND session_date=?",
                          (user, ex, d))
        sets = self.mem.sets_for(user, ex, d)
        reps, weights, diffs = [s["reps"] for s in sets], [s["weight_kg"] for s in sets], [s["difficulty"] for s in sets]
        out = calc.classify_outcome(reps, weights, diffs, old["planned_sets"] if old else None,
                                    old["target_reps"] if old else None)
        self.mem.delete_outcome(user, ex, d)
        self.mem.insert_outcome(user, {**out, "exercise_id": ex, "session_date": d, "plan_id": old["plan_id"] if old else None,
                                       "reps": reps, "planned_sets": old["planned_sets"] if old else None,
                                       "target_reps": old["target_reps"] if old else None,
                                       "planned_weight": old["planned_weight"] if old else None,
                                       "source_doc_id": old["source_doc_id"] if old else None, "status": "valid"})

    def release_hold(self, user: str, hold_id: int, note: str, actor: str = "user") -> dict:
        self.mem.get_hold(user, hold_id)
        res = self.mem.decide(user, "hold_release", hold_id, "approved", actor, note or "released by the user")
        self.log.log("safety", "hold.released", user_id=user, actor=actor,
                     detail={"hold_id": hold_id, "note": clean_text(note, 80),
                             "agent_judgement": "none: the user attests that a professional cleared them"})
        return {"status": "already_released" if res["already"] else "released", "hold_id": hold_id}

    # ---------------------------------------------------------------------------------- corrections ---
    def propose_equipment_change(self, user: str, *, set_items: list[str] | None = None, add: list[str] | None = None,
                                 remove: list[str] | None = None, reason: str = "") -> dict:
        cur = self.mem.current_equipment(user)
        if not cur:
            raise AgentError("no approved equipment yet")
        items = set(cur["items"]) if set_items is None else {x.strip().lower() for x in set_items}
        items |= {x.strip().lower() for x in (add or [])}
        items -= {x.strip().lower() for x in (remove or [])}
        if sorted(items) == sorted(cur["items"]):
            raise AgentError("that equipment list is identical to the approved one: nothing to change")
        eid = self.mem.propose_equipment(user, items=sorted(items), doc_id=None, reason=reason or "user correction")
        plan, cat = self.mem.current_plan(user), self.mem.catalogue(user)
        affected = [(i["exercise_id"], i["exercise_name"]) for i in (plan["items"] if plan else [])
                    if i["exercise_id"] in cat and not all(e in items for e in cat[i["exercise_id"]]["equipment"])]
        return {"status": "proposed", "equipment_id": eid, "old": cur["items"], "new": sorted(items),
                "affected_exercises": affected}

    def propose_profile_change(self, user: str, *, goal: str | None = None, days: int | None = None,
                               split: str | None = None, reason: str = "") -> dict:
        cur = self.mem.current_profile(user)
        if not cur:
            raise AgentError("no approved profile yet")
        new_goal = goal or cur["goal"]
        new_days = days or cur["days_per_week"]
        new_split = split or cur.get("split", "auto")
        if (new_goal, new_days, new_split) == (cur["goal"], cur["days_per_week"], cur.get("split", "auto")):
            raise AgentError("that goal/days/split is identical to the approved profile")
        pid = self.mem.propose_profile(user, goal=new_goal, days=new_days, units=cur["units"], program=cur["program"],
                                       starting_weights=cur["starting_weights"], doc_id=None,
                                       reason=reason or "user correction", split=new_split)
        return {"status": "proposed", "profile_id": pid,
                "old": {"goal": cur["goal"], "days": cur["days_per_week"], "split": cur.get("split", "auto")},
                "new": {"goal": new_goal, "days": new_days, "split": new_split}}

    def approve_change(self, user: str, kind: str, subject_id: int | None, approve: bool = True,
                       actor: str = "user") -> dict:
        pending = self.mem.pending_equipment(user) if kind == "equipment" else self.mem.pending_profile(user)
        if subject_id is None:
            if not pending:
                raise AgentError(f"no pending {kind} change")
            subject_id = pending["equipment_id" if kind == "equipment" else "profile_id"]
        res = self.mem.decide(user, kind, subject_id, "approved" if approve else "rejected", actor, "user correction")
        return {"status": "already_decided" if res["already"] else res["decision"], "kind": kind, "id": subject_id}

    # =============================================================================================
    # Resume, status, results
    # =============================================================================================
    def resume(self, user: str, replan: bool = False) -> dict:
        cyc = self.mem.latest_cycle(user)
        if not cyc:
            raise AgentError("nothing to resume: no cycle yet")
        cid, phase = cyc["cycle_id"], cyc["phase"]
        self.log.log("state", "resume", user_id=user, cycle_id=cid, detail={"phase": phase, "replan": replan})
        if phase == "APPROVED_EXPORT_PENDING":
            plan = self.mem.latest_plan_for_cycle(user, cid)
            return self._export(user, plan["plan_id"], cid)
        if phase == "AWAITING_ANSWERS":
            if self.mem.questions(user, cid, status="open"):
                return {**self.cycle_result(user, cid), "status": "still_waiting_for_answers"}
            self.mem.checkpoint(user, cid, "INGESTED")
        elif phase in ("AWAITING_APPROVAL", "REJECTED") and replan and cyc["cycle_no"] > 0:
            self.mem.checkpoint(user, cid, "INGESTED")
        elif phase in ("AWAITING_APPROVAL", "REJECTED") and replan and cyc["cycle_no"] == 0:
            raise AgentError("the baseline plan is built from your profile; change the profile instead")
        elif phase == "BLOCKED_SAFETY" and replan:
            self.mem.checkpoint(user, cid, "INGESTED")
        return self.advance(user, cid)

    def cycle_result(self, user: str, cycle_id: int) -> dict:
        cyc = self.mem.get_cycle(user, cycle_id)
        plan = self.mem.latest_plan_for_cycle(user, cycle_id)
        return {"status": cyc["phase"], "cycle": cyc, "plan": plan,
                "questions": self.mem.questions(user, cycle_id, status="open"),
                "holds": self.mem.open_holds(user, cycle_id)}

    def snapshot(self, user: str) -> dict:
        if not self.mem.user_exists(user):
            raise AgentError(f"unknown user '{user}'")
        cyc = self.mem.latest_cycle(user)
        return {"user_id": user, "display_name": self.mem.display_name(user),
                "profile": self.mem.current_profile(user), "pending_profile": self.mem.pending_profile(user),
                "equipment": self.mem.current_equipment(user), "pending_equipment": self.mem.pending_equipment(user),
                "profile_history": self.mem.profile_history(user), "equipment_history": self.mem.equipment_history(user),
                "current_plan": self.mem.current_plan(user), "latest_cycle": cyc,
                "proposal": self.mem.latest_plan_for_cycle(user, cyc["cycle_id"]) if cyc else None,
                "open_questions": self.mem.questions(user, status="open"), "holds": self.mem.open_holds(user),
                "failed_lifts": self.mem.failed_lifts(user), "missed": self.mem.missed_sessions(user),
                "counts": self.mem.counts(user)}

    def erase(self, user: str) -> int:
        n = self.mem.erase_user(user)
        out = Path(self.writer.out_dir) / user
        if out.exists():
            for p in out.iterdir():
                p.unlink()
            out.rmdir()
        return n
