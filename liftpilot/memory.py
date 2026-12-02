"""Tool 3 - memory_store: the persistent WRITE integration (SQLite is authoritative).

Design rules enforced here, not left to callers:
* every query is scoped by user_id (isolation); asking for another user's plan behaves exactly like 'not found';
* versioned facts are never overwritten: approving a new profile/equipment version marks the old one
  `superseded` with a timestamp, and a partial unique index guarantees a single current version;
* repeated imports are safe: files are keyed by SHA-256, sets by sha256(user|date|exercise|set_no),
  approvals by (user, subject) so a repeated approval is a no-op;
* recommendations (workout_plans/plan_items) and the user's decisions (approvals) live in separate tables.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import config
from .actionlog import ActionLog, FaultInjector
from .db import Database
from .tools.log_reader import CatalogueRow, ParsedLog, ProfileInput
from .util import jdumps, sha256_text, utc_now


class NotFound(LookupError):
    pass


class ApprovalError(ValueError):
    pass


@dataclass
class IngestResult:
    new_sets: int = 0
    duplicate_sets: int = 0
    mismatches: list[dict] = field(default_factory=list)
    done_dates: list[str] = field(default_factory=list)
    new_missed: int = 0
    duplicate_missed: int = 0


class MemoryStore:
    def __init__(self, db: Database, log: ActionLog, faults: FaultInjector | None = None):
        self.db = db
        self.log = log
        self.faults = faults or FaultInjector()

    # ------------------------------------------------------------------ helpers ------------------------
    def _read(self, user_id: str, name: str, detail: dict, cycle_id: int | None = None) -> None:
        self.log.log("memory_read", name, user_id=user_id, cycle_id=cycle_id, detail=detail)

    def _write(self, user_id: str, name: str, detail: dict, cycle_id: int | None = None,
               status: str = "ok", key: str | None = None) -> None:
        self.log.log("memory_write", name, user_id=user_id, cycle_id=cycle_id, detail=detail, status=status,
                     idempotency_key=key)

    # ------------------------------------------------------------------ users --------------------------
    def ensure_user(self, user_id: str, display_name: str) -> bool:
        with self.db.tx():
            row = self.db.one("SELECT 1 FROM users WHERE user_id=?", (user_id,))
            if row:
                return False
            self.db.execute("INSERT INTO users(user_id,display_name,created_at) VALUES (?,?,?)",
                            (user_id, display_name, utc_now()))
            self._write(user_id, "user.create", {"user_id": user_id})
            return True

    def user_exists(self, user_id: str) -> bool:
        return self.db.one("SELECT 1 FROM users WHERE user_id=?", (user_id,)) is not None

    def display_name(self, user_id: str) -> str:
        row = self.db.one("SELECT display_name FROM users WHERE user_id=?", (user_id,))
        return row["display_name"] if row else user_id

    def list_users(self) -> list[str]:
        return [r["user_id"] for r in self.db.all("SELECT user_id FROM users ORDER BY user_id")]

    # ------------------------------------------------------------------ source documents ---------------
    def register_source(self, user_id: str, kind: str, filename: str, sha: str, size: int, rows: int = 0,
                        rejected: int = 0, injection_flags: int = 0) -> tuple[int, bool]:
        """Idempotent on (user, kind, sha256). Returns (doc_id, is_new)."""
        with self.db.tx():
            row = self.db.one("SELECT doc_id FROM source_documents WHERE user_id=? AND kind=? AND sha256=?",
                              (user_id, kind, sha))
            if row:
                self._write(user_id, "source.register", {"kind": kind, "doc_id": row["doc_id"], "sha": sha[:12]},
                            status="skipped_duplicate", key=f"{kind}:{sha}")
                return row["doc_id"], False
            cur = self.db.execute(
                "INSERT INTO source_documents(user_id,kind,filename,sha256,byte_size,row_count,rejected_rows,"
                "injection_flags,imported_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (user_id, kind, filename, sha, size, rows, rejected, injection_flags, utc_now()))
            self._write(user_id, "source.register", {"kind": kind, "doc_id": cur.lastrowid, "sha": sha[:12],
                                                     "rows": rows, "rejected": rejected,
                                                     "injection_flags": injection_flags}, key=f"{kind}:{sha}")
            return cur.lastrowid, True

    def source_doc(self, user_id: str, doc_id: int):
        return self.db.one("SELECT * FROM source_documents WHERE user_id=? AND doc_id=?", (user_id, doc_id))

    def source_by_hash(self, user_id: str, kind: str, sha: str):
        return self.db.one("SELECT * FROM source_documents WHERE user_id=? AND kind=? AND sha256=?",
                           (user_id, kind, sha))

    # ------------------------------------------------------------------ profile / equipment versions ---
    def _next_version(self, table: str, user_id: str) -> int:
        row = self.db.one(f"SELECT COALESCE(MAX(version),0)+1 AS v FROM {table} WHERE user_id=?", (user_id,))
        return row["v"]

    def propose_profile(self, user_id: str, *, goal: str, days: int, units: str, program: list[str],
                        starting_weights: dict, doc_id: int | None, reason: str, split: str = "auto") -> int:
        with self.db.tx():
            self.db.execute("UPDATE profile_versions SET status='rejected' WHERE user_id=? AND status='pending'",
                            (user_id,))
            ver = self._next_version("profile_versions", user_id)
            cur = self.db.execute(
                "INSERT INTO profile_versions(user_id,version,goal,days_per_week,split,units,program_json,"
                "starting_weights_json,status,source_doc_id,change_reason,created_at,supersedes_id) "
                "VALUES (?,?,?,?,?,?,?,?,'pending',?,?,?,(SELECT profile_id FROM profile_versions "
                "WHERE user_id=? AND status='approved'))",
                (user_id, ver, goal, days, split or "auto", units, jdumps(program), jdumps(starting_weights),
                 doc_id, reason, utc_now(), user_id))
            self._write(user_id, "profile.propose", {"profile_id": cur.lastrowid, "version": ver, "goal": goal,
                                                     "days": days, "split": split or "auto", "reason": reason})
            return cur.lastrowid

    def propose_equipment(self, user_id: str, *, items: list[str], doc_id: int | None, reason: str) -> int:
        items = sorted(set(items))
        with self.db.tx():
            self.db.execute("UPDATE equipment_versions SET status='rejected' WHERE user_id=? AND status='pending'",
                            (user_id,))
            ver = self._next_version("equipment_versions", user_id)
            cur = self.db.execute(
                "INSERT INTO equipment_versions(user_id,version,items_json,status,source_doc_id,change_reason,"
                "created_at,supersedes_id) VALUES (?,?,?,'pending',?,?,?,(SELECT equipment_id FROM "
                "equipment_versions WHERE user_id=? AND status='approved'))",
                (user_id, ver, jdumps(items), doc_id, reason, utc_now(), user_id))
            self._write(user_id, "equipment.propose", {"equipment_id": cur.lastrowid, "version": ver,
                                                       "items": items, "reason": reason})
            return cur.lastrowid

    @staticmethod
    def _profile_row(row) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["program"] = json.loads(d.pop("program_json"))
        d["starting_weights"] = json.loads(d.pop("starting_weights_json"))
        return d

    @staticmethod
    def _equipment_row(row) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["items"] = json.loads(d.pop("items_json"))
        return d

    def current_profile(self, user_id: str, cycle_id: int | None = None) -> dict | None:
        row = self.db.one("SELECT * FROM profile_versions WHERE user_id=? AND status='approved'", (user_id,))
        self._read(user_id, "profile.current", {"version": row["version"] if row else None}, cycle_id)
        return self._profile_row(row)

    def current_equipment(self, user_id: str, cycle_id: int | None = None) -> dict | None:
        row = self.db.one("SELECT * FROM equipment_versions WHERE user_id=? AND status='approved'", (user_id,))
        self._read(user_id, "equipment.current", {"version": row["version"] if row else None}, cycle_id)
        return self._equipment_row(row)

    def pending_profile(self, user_id: str) -> dict | None:
        return self._profile_row(self.db.one(
            "SELECT * FROM profile_versions WHERE user_id=? AND status='pending' ORDER BY version DESC LIMIT 1",
            (user_id,)))

    def pending_equipment(self, user_id: str) -> dict | None:
        return self._equipment_row(self.db.one(
            "SELECT * FROM equipment_versions WHERE user_id=? AND status='pending' ORDER BY version DESC LIMIT 1",
            (user_id,)))

    def profile_history(self, user_id: str) -> list[dict]:
        return [self._profile_row(r) for r in self.db.all(
            "SELECT * FROM profile_versions WHERE user_id=? ORDER BY version", (user_id,))]

    def equipment_history(self, user_id: str) -> list[dict]:
        return [self._equipment_row(r) for r in self.db.all(
            "SELECT * FROM equipment_versions WHERE user_id=? ORDER BY version", (user_id,))]

    # ------------------------------------------------------------------ catalogue ----------------------
    def import_catalogue(self, user_id: str, rows: list[CatalogueRow], doc_id: int) -> int:
        with self.db.tx():
            self.db.execute("UPDATE catalogue_exercises SET active=0 WHERE user_id=? AND source_doc_id<>?",
                            (user_id, doc_id))
            n = 0
            for r in rows:
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO catalogue_exercises(user_id,exercise_id,source_doc_id,name,muscle_group,"
                    "movement_pattern,equipment_required,increment_kg,default_sets,default_reps,load_ratio,active)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                    (user_id, r.exercise_id, doc_id, r.name, r.muscle_group, r.movement_pattern,
                     r.equipment_required, r.increment_kg, r.default_sets, r.default_reps, r.load_ratio))
                n += cur.rowcount
            self.db.execute("UPDATE catalogue_exercises SET active=1 WHERE user_id=? AND source_doc_id=?",
                            (user_id, doc_id))
            self._write(user_id, "catalogue.import", {"doc_id": doc_id, "exercises": len(rows), "inserted": n})
            return n

    def catalogue(self, user_id: str, cycle_id: int | None = None) -> dict[str, dict]:
        rows = self.db.all("SELECT * FROM catalogue_exercises WHERE user_id=? AND active=1", (user_id,))
        out = {}
        for r in rows:
            d = dict(r)
            d["equipment"] = [e for e in d["equipment_required"].split(",") if e.strip()]
            d["equipment"] = [e.strip() for e in d["equipment"]]
            out[d["exercise_id"]] = d
        self._read(user_id, "catalogue.active", {"exercises": len(out)}, cycle_id)
        return out

    # ------------------------------------------------------------------ cycles / working state ---------
    def new_cycle(self, user_id: str, cycle_no: int, as_of: str, doc_id: int | None, memory_enabled: bool,
                  provider: str) -> int:
        with self.db.tx():
            now = utc_now()
            cur = self.db.execute(
                "INSERT INTO cycles(user_id,cycle_no,as_of,source_doc_id,phase,state_json,memory_enabled,provider,"
                "started_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (user_id, cycle_no, as_of, doc_id, "STARTED", "{}", int(memory_enabled), provider, now, now))
            self._write(user_id, "cycle.create", {"cycle_id": cur.lastrowid, "cycle_no": cycle_no, "as_of": as_of},
                        cur.lastrowid)
            return cur.lastrowid

    def get_cycle(self, user_id: str, cycle_id: int) -> dict:
        row = self.db.one("SELECT * FROM cycles WHERE user_id=? AND cycle_id=?", (user_id, cycle_id))
        if not row:
            raise NotFound(f"cycle {cycle_id}")
        d = dict(row)
        d["state"] = json.loads(d.pop("state_json") or "{}")
        return d

    def latest_cycle(self, user_id: str) -> dict | None:
        row = self.db.one("SELECT cycle_id FROM cycles WHERE user_id=? ORDER BY cycle_no DESC LIMIT 1", (user_id,))
        return self.get_cycle(user_id, row["cycle_id"]) if row else None

    def cycle_for_doc(self, user_id: str, doc_id: int) -> dict | None:
        row = self.db.one("SELECT cycle_id FROM cycles WHERE user_id=? AND source_doc_id=?", (user_id, doc_id))
        return self.get_cycle(user_id, row["cycle_id"]) if row else None

    def next_cycle_no(self, user_id: str) -> int:
        return self.db.one("SELECT COALESCE(MAX(cycle_no),-1)+1 AS n FROM cycles WHERE user_id=?",
                           (user_id,))["n"]

    def checkpoint(self, user_id: str, cycle_id: int, phase: str, state: dict | None = None,
                   completed: bool = False) -> None:
        """Persist the phase and a BOUNDED working-state document so an interrupted run can resume."""
        payload = bound_state(state) if state is not None else None
        with self.db.tx():
            if payload is None:
                self.db.execute("UPDATE cycles SET phase=?, updated_at=?, completed_at=COALESCE(?,completed_at) "
                                "WHERE user_id=? AND cycle_id=?",
                                (phase, utc_now(), utc_now() if completed else None, user_id, cycle_id))
            else:
                self.db.execute("UPDATE cycles SET phase=?, state_json=?, updated_at=?, "
                                "completed_at=COALESCE(?,completed_at) WHERE user_id=? AND cycle_id=?",
                                (phase, payload, utc_now(), utc_now() if completed else None, user_id, cycle_id))
            self._write(user_id, "cycle.checkpoint", {"phase": phase, "state_bytes": len(payload or "")}, cycle_id)

    # ------------------------------------------------------------------ plans (recommendations) --------
    def save_plan(self, user_id: str, cycle_id: int, as_of: str, items: list[dict], provider: str, blocked: bool,
                  profile_id: int | None, equipment_id: int | None) -> tuple[int, bool]:
        """Idempotent: an identical plan for the same cycle returns the existing plan. Returns (plan_id, created)."""
        digest = sha256_text(jdumps([[i["exercise_id"], i["action"], i.get("weight_kg"), i.get("sets"),
                                      i.get("target_reps")] for i in items]) + f"|{int(blocked)}|{profile_id}|{equipment_id}")
        with self.db.tx():
            last = self.db.one("SELECT plan_id, revision, plan_hash FROM workout_plans WHERE user_id=? AND cycle_id=?"
                               " ORDER BY revision DESC LIMIT 1", (user_id, cycle_id))
            if last and last["plan_hash"] == digest:
                self._write(user_id, "plan.save", {"plan_id": last["plan_id"]}, cycle_id, "skipped_duplicate",
                            f"plan:{cycle_id}:{digest[:12]}")
                return last["plan_id"], False
            revision = (last["revision"] + 1) if last else 1
            cur = self.db.execute(
                "INSERT INTO workout_plans(user_id,cycle_id,revision,as_of,profile_version_id,equipment_id,provider,"
                "blocked,plan_hash,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (user_id, cycle_id, revision, as_of, profile_id, equipment_id, provider, int(blocked), digest,
                 utc_now()))
            plan_id = cur.lastrowid
            for pos, it in enumerate(items, start=1):
                self.db.execute(
                    "INSERT INTO plan_items(plan_id,user_id,position,day_label,exercise_id,exercise_name,action,source,sets,"
                    "target_reps,weight_kg,swapped_from,rationale,evidence_json,flags_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (plan_id, user_id, pos, it.get("day_label", ""), it["exercise_id"], it["exercise_name"],
                     it["action"], it["source"], it.get("sets"), it.get("target_reps"), it.get("weight_kg"),
                     it.get("swapped_from"), it["rationale"], jdumps(it.get("evidence", [])),
                     jdumps(it.get("flags", []))))
            self._write(user_id, "plan.save", {"plan_id": plan_id, "revision": revision, "items": len(items),
                                               "blocked": blocked}, cycle_id, key=f"plan:{cycle_id}:{digest[:12]}")
            return plan_id, True

    def _plan_dict(self, row) -> dict:
        d = dict(row)
        d["items"] = []
        for it in self.db.all("SELECT * FROM plan_items WHERE plan_id=? ORDER BY position", (d["plan_id"],)):
            i = dict(it)
            i["evidence"] = json.loads(i.pop("evidence_json"))
            i["flags"] = json.loads(i.pop("flags_json"))
            d["items"].append(i)
        dec = self.db.one("SELECT decision, decided_at, actor, note FROM approvals WHERE user_id=? AND "
                          "subject_type='plan' AND subject_id=?", (d["user_id"], d["plan_id"]))
        d["decision"] = dec["decision"] if dec else None
        d["decided_at"] = dec["decided_at"] if dec else None
        d["decision_note"] = dec["note"] if dec else None
        return d

    def get_plan(self, user_id: str, plan_id: int) -> dict:
        row = self.db.one("SELECT * FROM workout_plans WHERE user_id=? AND plan_id=?", (user_id, plan_id))
        if row is None:
            other = self.db.one("SELECT user_id FROM workout_plans WHERE plan_id=?", (plan_id,))
            if other is not None:   # exists for someone else: audit the attempt, reveal nothing
                self.log.log("memory_read", "plan.get", status="denied", user_id=user_id,
                             detail={"plan_id": plan_id, "reason": "belongs to another user"})
            else:
                self.log.log("memory_read", "plan.get", status="error", user_id=user_id,
                             detail={"plan_id": plan_id, "reason": "not found"})
            raise NotFound(f"plan {plan_id}")
        self._read(user_id, "plan.get", {"plan_id": plan_id}, row["cycle_id"])
        return self._plan_dict(row)

    def current_plan(self, user_id: str, cycle_id: int | None = None) -> dict | None:
        """The latest APPROVED plan: the one the user is following now."""
        row = self.db.one(
            "SELECT p.* FROM workout_plans p JOIN approvals a ON a.user_id=p.user_id AND a.subject_type='plan' "
            "AND a.subject_id=p.plan_id AND a.decision='approved' WHERE p.user_id=? "
            "ORDER BY a.decided_at DESC, a.approval_id DESC LIMIT 1", (user_id,))
        self._read(user_id, "plan.current", {"plan_id": row["plan_id"] if row else None}, cycle_id)
        return self._plan_dict(row) if row else None

    def latest_plan_for_cycle(self, user_id: str, cycle_id: int) -> dict | None:
        row = self.db.one("SELECT * FROM workout_plans WHERE user_id=? AND cycle_id=? ORDER BY revision DESC LIMIT 1",
                          (user_id, cycle_id))
        return self._plan_dict(row) if row else None

    def plans_for_cycle(self, user_id: str, cycle_id: int) -> list[dict]:
        return [self._plan_dict(r) for r in self.db.all(
            "SELECT * FROM workout_plans WHERE user_id=? AND cycle_id=? ORDER BY revision", (user_id, cycle_id))]

    def prior_decisions(self, user_id: str, exercise_id: str, n: int = 3, cycle_id: int | None = None) -> list[dict]:
        """Earlier agent decisions for an exercise together with whether the user approved that plan."""
        rows = self.db.all(
            "SELECT i.action, i.weight_kg, i.rationale, p.plan_id, c.cycle_no, a.decision "
            "FROM plan_items i JOIN workout_plans p ON p.plan_id=i.plan_id "
            "JOIN cycles c ON c.cycle_id=p.cycle_id "
            "LEFT JOIN approvals a ON a.user_id=p.user_id AND a.subject_type='plan' AND a.subject_id=p.plan_id "
            "WHERE i.user_id=? AND i.exercise_id=? AND a.decision='approved' "
            "ORDER BY c.cycle_no DESC, p.revision DESC LIMIT ?", (user_id, exercise_id, n))
        out = [dict(r) for r in rows]
        self._read(user_id, "decisions.prior", {"exercise": exercise_id, "n": len(out)}, cycle_id)
        return out

    # ------------------------------------------------------------------ approvals ----------------------
    def decide(self, user_id: str, subject_type: str, subject_id: int, decision: str, actor: str,
               note: str = "") -> dict:
        """Record the USER's decision. Idempotent: a second decision on the same subject changes nothing."""
        if decision not in ("approved", "rejected"):
            raise ApprovalError("decision must be approved or rejected")
        if actor not in ("user", "scripted_user"):
            raise ApprovalError("approvals can only be given by the user")
        key = f"approve:{subject_type}:{subject_id}"
        with self.db.tx():
            existing = self.db.one("SELECT decision, decided_at FROM approvals WHERE user_id=? AND subject_type=? "
                                   "AND subject_id=?", (user_id, subject_type, subject_id))
            if existing:
                self.log.log("approval", f"{subject_type}.decide", status="skipped_duplicate", user_id=user_id,
                             actor=actor, idempotency_key=key,
                             detail={"subject_id": subject_id, "existing": existing["decision"]})
                return {"already": True, "decision": existing["decision"]}
            table = {"profile": ("profile_versions", "profile_id"), "equipment": ("equipment_versions", "equipment_id"),
                     "plan": ("workout_plans", "plan_id"), "hold_release": ("safety_holds", "hold_id")}.get(subject_type)
            if table is None:
                raise ApprovalError(f"unknown subject type {subject_type}")
            subject = self.db.one(f"SELECT * FROM {table[0]} WHERE user_id=? AND {table[1]}=?", (user_id, subject_id))
            if subject is None:
                raise NotFound(f"{subject_type} {subject_id}")
            now = utc_now()
            if subject_type in ("profile", "equipment"):
                if subject["status"] != "pending":
                    raise ApprovalError(f"{subject_type} {subject_id} is {subject['status']}, not pending")
                if decision == "approved":
                    self.db.execute(f"UPDATE {table[0]} SET status='superseded', superseded_at=? WHERE user_id=? "
                                    "AND status='approved'", (now, user_id))
                    self.db.execute(f"UPDATE {table[0]} SET status='approved', approved_at=? WHERE {table[1]}=?",
                                    (now, subject_id))
                else:
                    self.db.execute(f"UPDATE {table[0]} SET status='rejected' WHERE {table[1]}=?", (subject_id,))
            elif subject_type == "plan":
                if subject["blocked"] and decision == "approved":
                    raise ApprovalError("this plan is blocked by a safety hold and cannot be approved")
            elif subject_type == "hold_release":
                if subject["status"] != "open":
                    raise ApprovalError("hold already released")
                if decision == "approved":
                    self.db.execute("UPDATE safety_holds SET status='released', released_at=?, release_note=? "
                                    "WHERE hold_id=?", (now, note[:200], subject_id))
            self.db.execute("INSERT INTO approvals(user_id,subject_type,subject_id,decision,actor,note,decided_at) "
                            "VALUES (?,?,?,?,?,?,?)", (user_id, subject_type, subject_id, decision, actor,
                                                       note[:300], now))
            self.log.log("approval", f"{subject_type}.decide", user_id=user_id, actor=actor, idempotency_key=key,
                         detail={"subject_id": subject_id, "decision": decision})
            return {"already": False, "decision": decision}

    # ------------------------------------------------------------------ sessions / sets -----------------
    def plan_targets(self, user_id: str) -> tuple[dict[str, dict], int | None]:
        plan = self.current_plan(user_id)
        if not plan:
            return {}, None
        return {i["exercise_id"]: {"planned_sets": i["sets"], "target_reps": i["target_reps"],
                                   "planned_weight": i["weight_kg"], "action": i["action"]}
                for i in plan["items"] if i["action"] != "withheld"}, plan["plan_id"]

    def ingest_log(self, user_id: str, parsed: ParsedLog, doc_id: int) -> IngestResult:
        """Write sessions, sets and missed sessions in ONE transaction (all or nothing).

        A set that already exists with identical values is skipped (duplicate); one that exists with different
        values is NOT overwritten - it is returned as a mismatch so the user is asked.
        """
        res = IngestResult()
        now = utc_now()
        with self.db.tx():
            done_dates = sorted({r.date for r in parsed.set_rows})
            for d in done_dates:
                self.db.execute("INSERT OR IGNORE INTO sessions(user_id,session_date,label,status,source_doc_id,"
                                "imported_at) VALUES (?,?,?,'done',?,?)", (user_id, d, None, doc_id, now))
            res.done_dates = done_dates
            for idx, r in enumerate(parsed.set_rows):
                key = sha256_text(f"{user_id}|{r.date}|{r.exercise_id}|{r.set_no}")
                existing = self.db.one("SELECT set_id,reps,weight_kg,difficulty FROM set_logs "
                                       "WHERE user_id=? AND set_key=?", (user_id, key))
                if existing:
                    same = (existing["reps"], existing["weight_kg"], existing["difficulty"]) == \
                           (r.reps, r.weight_kg, r.difficulty)
                    if same:
                        res.duplicate_sets += 1
                    else:
                        res.mismatches.append({"set_id": existing["set_id"], "date": r.date,
                                               "exercise_id": r.exercise_id, "set_no": r.set_no,
                                               "stored": {"reps": existing["reps"], "weight_kg": existing["weight_kg"],
                                                          "difficulty": existing["difficulty"]},
                                               "new": {"reps": r.reps, "weight_kg": r.weight_kg,
                                                       "difficulty": r.difficulty}})
                    continue
                self.db.execute(
                    "INSERT INTO set_logs(user_id,session_date,exercise_id,set_no,reps,weight_kg,difficulty,note,"
                    "note_flag,set_key,source_doc_id,imported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (user_id, r.date, r.exercise_id, r.set_no, r.reps, r.weight_kg, r.difficulty, r.note,
                     r.note_flag, key, doc_id, now))
                res.new_sets += 1
                if idx == 0:
                    self.faults.check("memory_ingest")   # simulated crash after the first write -> must roll back
            for r in parsed.missed_rows:
                cur = self.db.execute("INSERT OR IGNORE INTO sessions(user_id,session_date,label,status,reason,"
                                      "source_doc_id,imported_at) VALUES (?,?,?,'missed',?,?,?)",
                                      (user_id, r.date, r.session or None, r.note, doc_id, now))
                if cur.rowcount:
                    res.new_missed += 1
                else:
                    res.duplicate_missed += 1
            self._write(user_id, "log.ingest", {"doc_id": doc_id, "new_sets": res.new_sets,
                                                "duplicate_sets": res.duplicate_sets,
                                                "mismatches": len(res.mismatches), "new_missed": res.new_missed},
                        key=f"log:{doc_id}")
        return res

    def sets_for(self, user_id: str, exercise_id: str, session_date: str) -> list[dict]:
        return [dict(r) for r in self.db.all(
            "SELECT * FROM set_logs WHERE user_id=? AND exercise_id=? AND session_date=? ORDER BY set_no",
            (user_id, exercise_id, session_date))]

    def exercises_in_session(self, user_id: str, session_date: str) -> list[str]:
        return [r["exercise_id"] for r in self.db.all(
            "SELECT DISTINCT exercise_id FROM set_logs WHERE user_id=? AND session_date=?", (user_id, session_date))]

    def insert_outcome(self, user_id: str, rec: dict) -> bool:
        with self.db.tx():
            cur = self.db.execute(
                "INSERT OR IGNORE INTO exercise_outcomes(user_id,exercise_id,session_date,plan_id,planned_sets,"
                "target_reps,planned_weight,top_weight,sets_completed,reps_json,failed_sets,avg_difficulty,volume_kg,"
                "e1rm_kg,result,status,source_doc_id,computed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user_id, rec["exercise_id"], rec["session_date"], rec.get("plan_id"), rec.get("planned_sets"),
                 rec.get("target_reps"), rec.get("planned_weight"), rec["top_weight"], rec["sets_completed"],
                 jdumps(rec["reps"]), rec["failed_sets"], rec["avg_difficulty"], rec["volume_kg"], rec["e1rm_kg"],
                 rec["result"], rec.get("status", "valid"), rec.get("source_doc_id"), utc_now()))
            self._write(user_id, "outcome.record", {"exercise": rec["exercise_id"], "date": rec["session_date"],
                                                    "result": rec["result"], "status": rec.get("status", "valid")},
                        status="ok" if cur.rowcount else "skipped_duplicate",
                        key=f"outcome:{rec['exercise_id']}:{rec['session_date']}")
            return bool(cur.rowcount)

    def set_outcome_status(self, user_id: str, exercise_id: str, session_date: str, status: str) -> None:
        with self.db.tx():
            self.db.execute("UPDATE exercise_outcomes SET status=? WHERE user_id=? AND exercise_id=? "
                            "AND session_date=?", (status, user_id, exercise_id, session_date))
            self._write(user_id, "outcome.status", {"exercise": exercise_id, "date": session_date, "status": status})

    def replace_set(self, user_id: str, set_id: int, reps: int, weight: float, difficulty: int) -> None:
        with self.db.tx():
            old = self.db.one("SELECT * FROM set_logs WHERE user_id=? AND set_id=?", (user_id, set_id))
            if old is None:
                raise NotFound(f"set {set_id}")
            self.db.execute("INSERT INTO set_revisions(user_id,set_id,old_json,replaced_at) VALUES (?,?,?,?)",
                            (user_id, set_id, jdumps({"reps": old["reps"], "weight_kg": old["weight_kg"],
                                                      "difficulty": old["difficulty"]}), utc_now()))
            self.db.execute("UPDATE set_logs SET reps=?, weight_kg=?, difficulty=? WHERE user_id=? AND set_id=?",
                            (reps, weight, difficulty, user_id, set_id))
            self._write(user_id, "set.replace", {"set_id": set_id})

    def delete_outcome(self, user_id: str, exercise_id: str, session_date: str) -> None:
        self.db.execute("DELETE FROM exercise_outcomes WHERE user_id=? AND exercise_id=? AND session_date=?",
                        (user_id, exercise_id, session_date))

    def history(self, user_id: str, exercise_id: str, n: int = 6, cycle_id: int | None = None) -> list[dict]:
        """Valid performed outcomes, newest first (the evidence window)."""
        rows = self.db.all(
            "SELECT * FROM exercise_outcomes WHERE user_id=? AND exercise_id=? AND status='valid' "
            "AND result NOT IN ('not_performed','unplanned') ORDER BY session_date DESC LIMIT ?",
            (user_id, exercise_id, n))
        out = [self._outcome_dict(r) for r in rows]
        self._read(user_id, "history.exercise", {"exercise": exercise_id, "sessions": [o["session_date"] for o in out]},
                   cycle_id)
        return out

    def latest_outcome_any(self, user_id: str, exercise_id: str) -> dict | None:
        row = self.db.one("SELECT * FROM exercise_outcomes WHERE user_id=? AND exercise_id=? AND status<>'discarded' "
                          "ORDER BY session_date DESC LIMIT 1", (user_id, exercise_id))
        return self._outcome_dict(row) if row else None

    def quarantined(self, user_id: str) -> list[dict]:
        return [self._outcome_dict(r) for r in self.db.all(
            "SELECT * FROM exercise_outcomes WHERE user_id=? AND status='quarantined'", (user_id,))]

    @staticmethod
    def _outcome_dict(row) -> dict:
        d = dict(row)
        d["reps"] = json.loads(d.pop("reps_json"))
        return d

    def failed_lifts(self, user_id: str, cycle_id: int | None = None) -> list[dict]:
        rows = self.db.all("SELECT exercise_id, session_date, top_weight, target_reps, reps_json FROM exercise_outcomes "
                           "WHERE user_id=? AND result='failed' AND status='valid' ORDER BY session_date",
                           (user_id,))
        out = [dict(r) for r in rows]
        self._read(user_id, "failed_lifts.all", {"count": len(out)}, cycle_id)
        return out

    def missed_sessions(self, user_id: str, cycle_id: int | None = None) -> list[dict]:
        out = [dict(r) for r in self.db.all(
            "SELECT session_date, label, reason FROM sessions WHERE user_id=? AND status='missed' "
            "ORDER BY session_date", (user_id,))]
        self._read(user_id, "missed_sessions.all", {"dates": [m["session_date"] for m in out]}, cycle_id)
        return out

    def recent_notes(self, user_id: str, session_date: str, limit: int = 3) -> list[str]:
        """Ordinary (unflagged) notes from one session, for LLM context. Flagged notes are never returned."""
        return [r["note"] for r in self.db.all(
            "SELECT DISTINCT note FROM set_logs WHERE user_id=? AND session_date=? AND note<>'' AND note_flag='' "
            "LIMIT ?", (user_id, session_date, limit))]

    # ------------------------------------------------------------------ questions ----------------------
    def add_question(self, user_id: str, cycle_id: int, exercise_id: str | None, code: str, question: str,
                     options: list[str], detail: dict) -> int:
        with self.db.tx():
            cur = self.db.execute(
                "INSERT OR IGNORE INTO pending_questions(user_id,cycle_id,exercise_id,code,question,options_json,"
                "detail_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (user_id, cycle_id, exercise_id or "", code, question, jdumps(options), jdumps(detail), utc_now()))
            row = self.db.one("SELECT question_id FROM pending_questions WHERE user_id=? AND cycle_id=? AND code=? "
                              "AND exercise_id=?", (user_id, cycle_id, code, exercise_id or ""))
            self._write(user_id, "question.add", {"question_id": row["question_id"], "code": code,
                                                  "exercise": exercise_id},
                        cycle_id, status="ok" if cur.rowcount else "skipped_duplicate")
            return row["question_id"]

    def questions(self, user_id: str, cycle_id: int | None = None, status: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM pending_questions WHERE user_id=?", [user_id]
        if cycle_id is not None:
            sql += " AND cycle_id=?"; params.append(cycle_id)
        if status:
            sql += " AND status=?"; params.append(status)
        out = []
        for r in self.db.all(sql + " ORDER BY question_id", params):
            d = dict(r)
            d["options"] = json.loads(d.pop("options_json"))
            d["detail"] = json.loads(d.pop("detail_json"))
            out.append(d)
        return out

    def answer_question(self, user_id: str, question_id: int, answer: str) -> dict:
        with self.db.tx():
            row = self.db.one("SELECT * FROM pending_questions WHERE user_id=? AND question_id=?",
                              (user_id, question_id))
            if row is None:
                raise NotFound(f"question {question_id}")
            options = json.loads(row["options_json"])
            if row["status"] == "answered":
                self.log.log("memory_write", "question.answer", status="skipped_duplicate", user_id=user_id,
                             idempotency_key=f"answer:{question_id}", detail={"existing": row["answer"]})
                return {"already": True, "answer": row["answer"], "code": row["code"],
                        "exercise_id": row["exercise_id"], "detail": json.loads(row["detail_json"]),
                        "cycle_id": row["cycle_id"]}
            if answer not in options:
                raise ApprovalError(f"answer must be one of {options}")
            self.db.execute("UPDATE pending_questions SET status='answered', answer=?, answered_at=? "
                            "WHERE question_id=?", (answer, utc_now(), question_id))
            self._write(user_id, "question.answer", {"question_id": question_id, "answer": answer},
                        row["cycle_id"], key=f"answer:{question_id}")
            return {"already": False, "answer": answer, "code": row["code"], "exercise_id": row["exercise_id"],
                    "detail": json.loads(row["detail_json"]), "cycle_id": row["cycle_id"]}

    # ------------------------------------------------------------------ safety holds -------------------
    def create_hold(self, user_id: str, scope: str, excerpt: str, session_date: str, doc_id: int | None) -> int:
        with self.db.tx():
            cur = self.db.execute("INSERT OR IGNORE INTO safety_holds(user_id,scope,excerpt,session_date,source_doc_id,"
                                  "created_at) VALUES (?,?,?,?,?,?)",
                                  (user_id, scope, excerpt, session_date, doc_id, utc_now()))
            row = self.db.one("SELECT hold_id FROM safety_holds WHERE user_id=? AND scope=? AND session_date=?",
                              (user_id, scope, session_date))
            self.log.log("safety", "hold.create", user_id=user_id,
                         status="ok" if cur.rowcount else "skipped_duplicate",
                         detail={"hold_id": row["hold_id"], "scope": scope, "date": session_date})
            return row["hold_id"]

    def open_holds(self, user_id: str, cycle_id: int | None = None) -> list[dict]:
        out = [dict(r) for r in self.db.all(
            "SELECT * FROM safety_holds WHERE user_id=? AND status='open' ORDER BY hold_id", (user_id,))]
        self._read(user_id, "holds.open", {"holds": [h["hold_id"] for h in out]}, cycle_id)
        return out

    def get_hold(self, user_id: str, hold_id: int) -> dict:
        row = self.db.one("SELECT * FROM safety_holds WHERE user_id=? AND hold_id=?", (user_id, hold_id))
        if row is None:
            raise NotFound(f"hold {hold_id}")
        return dict(row)

    # ------------------------------------------------------------------ erase / stats ------------------
    def erase_user(self, user_id: str) -> int:
        """Right to be forgotten: removes every row of the user (CASCADE) and keeps only a hashed tombstone."""
        tables = ["source_documents", "profile_versions", "equipment_versions", "catalogue_exercises", "cycles",
                  "workout_plans", "plan_items", "approvals", "sessions", "set_logs", "set_revisions",
                  "exercise_outcomes", "pending_questions", "safety_holds", "llm_calls", "export_registry"]
        with self.db.tx():
            total = sum(self.db.one(f"SELECT COUNT(*) c FROM {t} WHERE user_id=?", (user_id,))["c"] for t in tables)
            total += self.db.one("SELECT COUNT(*) c FROM action_log WHERE user_id=?", (user_id,))["c"] + 1
            self.db.execute("DELETE FROM action_log WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
            self.db.execute("INSERT INTO erasure_log(user_hash,erased_at,rows_deleted) VALUES (?,?,?)",
                            (sha256_text(user_id)[:16], utc_now(), total))
        return total

    def counts(self, user_id: str) -> dict:
        names = {"sets": "set_logs", "sessions_done": "sessions WHERE status='done'",
                 "sessions_missed": "sessions WHERE status='missed'", "outcomes": "exercise_outcomes",
                 "plans": "workout_plans", "approvals": "approvals"}
        out = {}
        for label, table in names.items():
            if " WHERE " in table:
                t, cond = table.split(" WHERE ", 1)
                out[label] = self.db.one(f"SELECT COUNT(*) c FROM {t} WHERE user_id=? AND {cond}", (user_id,))["c"]
            else:
                out[label] = self.db.one(f"SELECT COUNT(*) c FROM {table} WHERE user_id=?", (user_id,))["c"]
        return out


def bound_state(state: dict) -> str:
    """Working state must stay small. Oversized lists are truncated and the fact is recorded."""
    text = jdumps(state)
    if len(text.encode("utf-8")) <= config.MAX_STATE_BYTES:
        return text
    trimmed = dict(state)
    trimmed["truncated"] = True
    for key in sorted(trimmed, key=lambda k: -len(jdumps(trimmed[k]))):
        if isinstance(trimmed[key], (list, dict)) and len(jdumps(trimmed[key])) > 1024:
            trimmed[key] = f"<trimmed {len(jdumps(trimmed[key]))} bytes>"
        if len(jdumps(trimmed).encode("utf-8")) <= config.MAX_STATE_BYTES:
            break
    return jdumps(trimmed)[: config.MAX_STATE_BYTES]
