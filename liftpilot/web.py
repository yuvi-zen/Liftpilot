"""Web front end for LiftPilot (standard library only).

    python -m liftpilot.web                      # http://127.0.0.1:8000
    python -m liftpilot.web --db demo_runs/web.db --out demo_runs/web_exports --port 8000

It is a thin layer over the same Coordinator the CLI uses: every button calls the same method, so the
permission rules, approvals, SQLite memory, retries and audit log are identical. Nothing here decides
anything about training; this module only turns form input into the files the agent already reads
(profile.json / log.csv) and returns the agent's own results as JSON.
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config
from .actionlog import ToolError
from .agent import AgentError, Coordinator
from .memory import ApprovalError, NotFound
from .splits import split_options
from .tools.log_reader import LogFormatError, read_catalogue

ROOT = config.ROOT
STATIC = ROOT / "web"
SAMPLES = ROOT / "data" / "sample"
CATALOGUE = SAMPLES / "catalogue.csv"
USER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

INSPECTABLE = {
    "sets": "SELECT set_id,session_date,exercise_id,set_no,reps,weight_kg,difficulty,note_flag FROM set_logs WHERE user_id=? ORDER BY session_date,exercise_id,set_no",
    "outcomes": "SELECT exercise_id,session_date,planned_weight,top_weight,reps_json,failed_sets,avg_difficulty,e1rm_kg,volume_kg,result,status FROM exercise_outcomes WHERE user_id=? ORDER BY session_date,exercise_id",
    "sessions": "SELECT session_date,label,status,reason FROM sessions WHERE user_id=? ORDER BY session_date",
    "approvals": "SELECT approval_id,subject_type,subject_id,decision,actor,note,decided_at FROM approvals WHERE user_id=? ORDER BY approval_id",
    "plans": "SELECT plan_id,cycle_id,revision,as_of,blocked,provider,created_at FROM workout_plans WHERE user_id=? ORDER BY plan_id",
    "documents": "SELECT doc_id,kind,filename,substr(sha256,1,12) AS sha,row_count,rejected_rows,injection_flags FROM source_documents WHERE user_id=? ORDER BY doc_id",
    "holds": "SELECT hold_id,scope,session_date,status,excerpt,release_note FROM safety_holds WHERE user_id=? ORDER BY hold_id",
    "llm": "SELECT call_id,cycle_id,provider,model,attempt,status,prompt_tokens,completion_tokens,latency_ms,error FROM llm_calls WHERE user_id=? ORDER BY call_id",
    "cycles": "SELECT cycle_id,cycle_no,as_of,phase,memory_enabled,provider FROM cycles WHERE user_id=? ORDER BY cycle_no",
    "exports": "SELECT export_id,plan_id,kind,path,substr(content_sha,1,12) AS sha,created_at FROM export_registry WHERE user_id=? ORDER BY export_id",
}


class BadRequest(Exception):
    pass


class App:
    def __init__(self, settings: config.Settings):
        self.settings = settings
        self.inputs = Path(settings.db_path).resolve().parent / (Path(settings.db_path).stem + "_inputs")
        self.lock = threading.Lock()          # SQLite writes are serialised; one lifter at a time is fine
        self.agent().log.log("state", "process.start", detail={"pid": os.getpid(), "cmd": "web", "provider": settings.provider})

    def agent(self) -> Coordinator:
        return Coordinator.create(self.settings)

    # ---- helpers --------------------------------------------------------------------------------
    @staticmethod
    def user(d: dict) -> str:
        u = str(d.get("user") or "").strip().lower()
        if not USER_RE.match(u):
            raise BadRequest("choose a user first (letters, digits, - or _)")
        return u

    def save_input(self, user: str, name: str, content: str) -> Path:
        folder = self.inputs / user
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / name
        p.write_text(content, encoding="utf-8", newline="")
        return p

    def catalogue(self) -> list[dict]:
        rows = read_catalogue(str(CATALOGUE))[0]
        return [dataclasses.asdict(r) if dataclasses.is_dataclass(r) else dict(r) for r in rows]

    # ---- GET ------------------------------------------------------------------------------------
    def get(self, path: str, q: dict):
        a = self.agent()
        if path == "/api/info":
            return {"provider": self.settings.provider, "model": self.settings.groq_model if self.settings.provider == "groq" else "offline rule-based stand-in",
                    "db": str(self.settings.db_path), "out": str(self.settings.output_dir), "splits": split_options()}
        if path == "/api/users":
            return [dict(r) for r in a.db.all("SELECT user_id, display_name, created_at FROM users ORDER BY created_at")]
        if path == "/api/catalogue":
            return self.catalogue()
        if path == "/api/samples":
            out = {"profiles": {}, "logs": {}}
            for d in sorted(SAMPLES.iterdir()):
                if d.is_dir():
                    for f in sorted(d.glob("*")):
                        if f.name == "profile.json":
                            out["profiles"][d.name] = json.loads(f.read_text(encoding="utf-8"))
                        elif f.suffix == ".csv":
                            out["logs"][f"{d.name}/{f.name}"] = f.read_text(encoding="utf-8")
            return out
        user = self.user({k: v[0] for k, v in q.items()})
        if path == "/api/state":
            return a.snapshot(user)
        if path == "/api/log":
            n = min(int(q.get("n", ["60"])[0]), 500)
            return [dict(r) for r in a.log.tail(user, n)]
        if path == "/api/table":
            name = q.get("name", [""])[0]
            if name not in INSPECTABLE:
                raise BadRequest("unknown table")
            return [dict(r) for r in a.db.all(INSPECTABLE[name], (user,))]
        if path == "/api/plans":
            rows = [dict(r) for r in a.db.all(
                "SELECT p.plan_id, c.cycle_no, p.revision, p.as_of, p.provider, p.blocked, p.created_at, "
                "(SELECT decision FROM approvals ap WHERE ap.user_id=p.user_id AND ap.subject_type='plan' AND ap.subject_id=p.plan_id ORDER BY approval_id DESC LIMIT 1) AS decision "
                "FROM workout_plans p JOIN cycles c ON c.cycle_id=p.cycle_id WHERE p.user_id=? ORDER BY p.plan_id", (user,))]
            for r in rows:
                r["items"] = [dict(i) for i in a.db.all(
                    "SELECT position,day_label,exercise_id,exercise_name,action,source,sets,target_reps,weight_kg,swapped_from,rationale FROM plan_items WHERE plan_id=? ORDER BY position", (r["plan_id"],))]
            return rows
        raise NotFound("no such endpoint")

    # ---- POST -----------------------------------------------------------------------------------
    def post(self, path: str, d: dict):
        with self.lock:
            return self._post(path, d)

    def _post(self, path: str, d: dict):
        a = self.agent()
        if path == "/api/onboard":
            user = self.user({"user": d.get("user_id")})
            program = [str(x) for x in d.get("program") or []]
            if not program:
                raise BadRequest("select at least one exercise for your program")
            raw_w = d.get("starting_weights_kg") or {}
            weights = {}
            for k in program:
                if k not in raw_w or raw_w[k] in ("", None):
                    raise BadRequest(f"enter a starting weight for {k}")
                try:
                    weights[k] = float(raw_w[k])
                except (TypeError, ValueError):
                    raise BadRequest(f"invalid starting weight for {k}")
            prof = {"user_id": user, "display_name": str(d.get("display_name") or user)[:60], "goal": d.get("goal") or "strength",
                    "days_per_week": int(d.get("days_per_week") or 3), "split": str(d.get("split") or "auto"), "units": "kg",
                    "equipment": [str(x) for x in d.get("equipment") or []], "program": program,
                    "starting_weights_kg": weights}
            text = json.dumps(prof, indent=2)
            name = f"profile_{hashlib.sha256(text.encode()).hexdigest()[:8]}.json"
            p = self.save_input(user, name, text)
            return a.onboard(str(p), str(CATALOGUE))
        user = self.user(d)
        if path == "/api/approve_baseline":
            return a.approve_baseline(user, "user", d.get("as_of") or None)
        if path == "/api/approve_plan":
            return a.approve_plan(user, int(d["plan_id"]), approve=bool(d.get("approve", True)), note=str(d.get("note") or ""))
        if path == "/api/approve_change":
            kind = d.get("kind")
            if kind not in ("equipment", "profile"):
                raise BadRequest("kind must be equipment or profile")
            return a.approve_change(user, kind, d.get("subject_id"), approve=bool(d.get("approve", True)))
        if path == "/api/cycle":
            csv_text = d.get("csv") or self.build_csv(d.get("sessions") or [])
            sha = hashlib.sha256(csv_text.encode()).hexdigest()[:8]
            p = self.save_input(user, f"log_{sha}.csv", csv_text)
            return a.start_cycle(user, str(p), d.get("as_of") or None, memory_enabled=bool(d.get("memory", True)))
        if path == "/api/answer":
            return a.answer(user, int(d["question_id"]), str(d["choice"]))
        if path == "/api/resume":
            return a.resume(user, bool(d.get("replan")))
        if path == "/api/change_equipment":
            split = lambda v: [x for x in (v or []) if x]
            return a.propose_equipment_change(user, set_items=split(d.get("set")) or None, add=split(d.get("add")) or None,
                                              remove=split(d.get("remove")) or None, reason=str(d.get("reason") or ""))
        if path == "/api/change_profile":
            return a.propose_profile_change(user, goal=d.get("goal") or None, days=int(d["days"]) if d.get("days") else None,
                                            split=d.get("split") or None, reason=str(d.get("reason") or ""))
        if path == "/api/release_hold":
            return a.release_hold(user, int(d["hold_id"]), str(d.get("note") or ""))
        if path == "/api/export":
            plan = a.mem.current_plan(user)
            if not plan:
                raise AgentError("no approved plan to export")
            return a._export(user, plan["plan_id"], plan["cycle_id"])
        if path == "/api/erase":
            if d.get("confirm") != user:
                raise AgentError("type the user name to confirm erasing")
            return {"erased_rows": a.erase(user)}
        raise NotFound("no such endpoint")

    @staticmethod
    def build_csv(sessions: list[dict]) -> str:
        """Turn the form's sessions into the same CSV the CLI reads (the agent still validates every row)."""
        if not sessions:
            raise BadRequest("add at least one session")
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["date", "session", "exercise_id", "set_no", "reps", "weight_kg", "difficulty", "status", "note"])
        for s in sessions:
            date, label = str(s.get("date") or ""), str(s.get("label") or "")
            if s.get("status") == "missed":
                w.writerow([date, label, "", "", "", "", "", "missed", s.get("reason") or ""])
                continue
            for ex in s.get("exercises") or []:
                for i, st in enumerate(ex.get("sets") or [], 1):
                    w.writerow([date, label, ex.get("exercise_id"), i, st.get("reps"), st.get("weight"), st.get("difficulty"), "done", st.get("note") or ""])
        return buf.getvalue()


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write("[web] " + fmt % args + "\n")

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text") or ctype == "application/json" else ""))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, default=str, ensure_ascii=False).encode())

        def _guard(self, fn):
            try:
                self._json(200, fn())
            except (AgentError, NotFound, ApprovalError, LogFormatError, BadRequest) as exc:
                self._json(400, {"error": str(exc), "kind": "refused"})
            except ToolError as exc:
                self._json(500, {"error": f"{exc}. State is saved; press Resume (repeating is safe).", "kind": "tool_failure"})
            except (KeyError, ValueError, TypeError) as exc:
                self._json(400, {"error": f"invalid input: {exc}", "kind": "invalid"})
            except Exception as exc:  # noqa: BLE001 - never crash the server in front of a reviewer
                self._json(500, {"error": f"{type(exc).__name__}: {exc}", "kind": "server"})

        def do_GET(self):
            u = urlparse(self.path)
            if u.path.startswith("/api/"):
                return self._guard(lambda: app.get(u.path, parse_qs(u.query)))
            f = STATIC / ("index.html" if u.path in ("/", "") else u.path.lstrip("/"))
            if f.is_file() and STATIC in f.resolve().parents:
                ct = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}.get(f.suffix, "application/octet-stream")
                return self._send(200, f.read_bytes(), ct)
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            u = urlparse(self.path)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 2_000_000:
                    return self._json(400, {"error": "request too large"})
                data = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json(400, {"error": "body must be JSON"})
            self._guard(lambda: app.post(u.path, data))

    return H


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="LiftPilot web app")
    ap.add_argument("--db"); ap.add_argument("--out")
    ap.add_argument("--provider", choices=["groq", "offline"])
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args(argv)
    s = config.Settings.load()
    ch = {}
    if a.db: ch["db_path"] = type(s.db_path)(a.db)
    if a.out: ch["output_dir"] = type(s.output_dir)(a.out)
    if a.provider: ch["provider"] = a.provider
    s = dataclasses.replace(s, **ch)
    app = App(s)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(app))
    print(f"LiftPilot web  ->  http://{a.host}:{a.port}\n  provider: {s.provider}   db: {s.db_path}   exports: {s.output_dir}\n  Ctrl+C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
