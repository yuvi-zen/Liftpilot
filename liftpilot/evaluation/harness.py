"""Evaluation helpers: run the real CLI as separate OS processes and verify results straight from SQLite."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "data" / "sample"
CATALOGUE = SAMPLE / "catalogue.csv"


@dataclass
class Run:
    args: list[str]
    rc: int
    out: str
    err: str
    secs: float


@dataclass
class Result:
    sid: str
    name: str
    input: str
    saved_state: str
    expected: str
    checks: list[tuple[str, bool]] = field(default_factory=list)
    observed: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(ok for _, ok in self.checks)

    def check(self, label: str, ok: bool) -> None:
        self.checks.append((label, bool(ok)))


class Ctx:
    """One evaluation session: a scratch folder, a provider, and a transcript of every CLI call."""

    def __init__(self, provider: str, workdir: Path | None = None):
        self.provider = provider
        if workdir:
            self.work = Path(workdir)
            self.work.mkdir(parents=True, exist_ok=True)
        else:
            import tempfile
            self.work = Path(tempfile.mkdtemp(prefix="liftpilot_eval_"))
        self.transcript: list[str] = []
        self.runs: list[Run] = []

    # -- paths ---------------------------------------------------------------------------------
    def db(self, name: str) -> Path:
        return self.work / f"{name}.db"

    def out(self, name: str) -> Path:
        return self.work / f"{name}_out"

    # -- running the real program ---------------------------------------------------------------
    def cli(self, name: str, *args: str, faults: str | None = None, quiet: bool = False) -> Run:
        env = dict(os.environ)
        env.update({"LIFTPILOT_DB": str(self.db(name)), "LIFTPILOT_OUTPUT_DIR": str(self.out(name)),
                    "LIFTPILOT_PROVIDER": self.provider, "PYTHONPATH": str(ROOT)})
        env.pop("LIFTPILOT_FAULTS", None)
        if faults:
            env["LIFTPILOT_FAULTS"] = faults
        cmd = [sys.executable, "-m", "liftpilot", *args]
        t0 = time.perf_counter()
        p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180)
        run = Run(list(args), p.returncode, p.stdout, p.stderr, time.perf_counter() - t0)
        self.runs.append(run)
        if not quiet:
            shown = " ".join(a if " " not in a else f'"{a}"' for a in args)
            prefix = f"FAULTS={faults} " if faults else ""
            self.transcript.append(f"$ {prefix}python -m liftpilot {shown}   [db={name}, exit={p.returncode}, {run.secs:.2f}s]")
            body = (p.stdout + (("\n[stderr] " + p.stderr) if p.stderr.strip() else "")).rstrip()
            self.transcript.append(body + "\n")
        return run

    def q(self, name: str, sql: str, params: tuple = ()) -> list[dict]:
        con = sqlite3.connect(f"file:{self.db(name)}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            con.close()

    def snapshot(self, src: str, dst: str) -> None:
        """Consistent copy of a database (SQLite online backup) so ON and OFF runs start from identical state."""
        a = sqlite3.connect(self.db(src))
        b = sqlite3.connect(self.db(dst))
        a.backup(b)
        a.close(); b.close()
        if self.out(src).exists():
            shutil.copytree(self.out(src), self.out(dst), dirs_exist_ok=True)

    # -- independent readers --------------------------------------------------------------------
    def latest_plan_id(self, name: str, user: str, cycle_no: int | None = None) -> int | None:
        if cycle_no is None:
            rows = self.q(name, "SELECT MAX(plan_id) m FROM workout_plans WHERE user_id=?", (user,))
        else:
            rows = self.q(name, "SELECT MAX(p.plan_id) m FROM workout_plans p JOIN cycles c ON c.cycle_id=p.cycle_id "
                                "WHERE p.user_id=? AND c.cycle_no=?", (user, cycle_no))
        return rows[0]["m"]

    def plan(self, name: str, plan_id: int) -> dict[str, dict]:
        rows = self.q(name, "SELECT * FROM plan_items WHERE plan_id=? ORDER BY position", (plan_id,))
        out = {}
        for r in rows:
            r["evidence"] = json.loads(r["evidence_json"])
            out[r["exercise_id"]] = r
        return out

    def plan_summary(self, name: str, plan_id: int) -> dict[str, tuple]:
        return {k: (v["action"], v["weight_kg"]) for k, v in self.plan(name, plan_id).items()}


def fmt_plan(summary: dict) -> str:
    return ", ".join(f"{k} {a}" + (f" {w:g}" if w is not None else "") for k, (a, w) in sorted(summary.items()))


def user_profile(tmp: Path, user: str, base: str = "alex") -> Path:
    """Copy a sample profile under a new fictional user id (for scenarios that need a fresh user)."""
    data = json.loads((SAMPLE / base / "profile.json").read_text())
    data["user_id"], data["display_name"] = user, f"{user.title()} (fictional)"
    p = tmp / f"{user}_profile.json"
    p.write_text(json.dumps(data, indent=2))
    return p
