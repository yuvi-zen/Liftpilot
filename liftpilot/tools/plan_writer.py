"""Tool 4 - plan_writer: the controlled write. Exports an APPROVED plan to Markdown and Excel.

SQLite stays authoritative; the files are review views. Manual notes are protected:
* Markdown: only the text between the LIFTPILOT markers is replaced; everything else is the user's.
  If the markers were deleted, the generated text goes to a sidecar file and the user's file is untouched.
* Excel: 'Current Plan' is regenerated; 'Plan History' is upserted by (plan_id, exercise_id) and its
  'My notes' column is never written once a row exists; the 'My Notes' sheet is created once and never touched.
* Writes are atomic (temp file + os.replace) and idempotent (export_registry keyed by content hash).
Nothing is exported unless the plan has a recorded user approval.
"""
from __future__ import annotations

import os
from pathlib import Path

from openpyxl import Workbook, load_workbook

from ..actionlog import ActionLog, FaultInjector, ToolError, TransientToolError
from ..db import Database
from ..memory import MemoryStore
from ..util import jdumps, sha256_text, utc_now

BEGIN = "<!-- LIFTPILOT:BEGIN generated -->"
END = "<!-- LIFTPILOT:END generated -->"
MANUAL_HEADING = "## My notes (LiftPilot never edits anything below this line)"
HISTORY_HEADERS = ["plan_id", "exercise_id", "cycle", "as_of", "action", "plan", "why", "evidence", "My notes"]


def safe_cell(value):
    """Neutralise spreadsheet formula injection from any text that originated outside the program."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _fmt_plan(item: dict) -> str:
    if item["weight_kg"] is None:
        return "no plan (see note)"
    return f"{item['sets']}x{item['target_reps']} @ {item['weight_kg']:g} kg"


class PlanWriter:
    def __init__(self, db: Database, memory: MemoryStore, log: ActionLog, out_dir: str | Path,
                 faults: FaultInjector | None = None):
        self.db, self.memory, self.log = db, memory, log
        self.out_dir = Path(out_dir)
        self.faults = faults or FaultInjector()

    # ------------------------------------------------------------------ public -------------------------
    def export(self, user_id: str, plan_id: int) -> dict:
        plan = self.memory.get_plan(user_id, plan_id)
        if plan["decision"] != "approved":
            raise ToolError("only an approved plan can be exported")
        cycle = self.memory.get_cycle(user_id, plan["cycle_id"])
        user_dir = self.out_dir / user_id
        user_dir.mkdir(parents=True, exist_ok=True)
        results = {}
        results["markdown"] = self._export_markdown(user_id, plan, cycle, user_dir)
        results["excel"] = self._export_excel(user_id, plan, cycle, user_dir)
        return results

    # ------------------------------------------------------------------ markdown -----------------------
    def _generated_markdown(self, user_id: str, plan: dict, cycle: dict) -> str:
        name = self.memory.display_name(user_id)
        lines = [BEGIN,
                 f"# LiftPilot plan for {name} ({user_id})",
                 "",
                 f"- Plan #{plan['plan_id']} (revision {plan['revision']}) from cycle {cycle['cycle_no']}, "
                 f"planned as of {plan['as_of']}",
                 f"- Approved by the user at {plan['decided_at']} (decision recorded separately from the recommendation)",
                 f"- Source of truth: SQLite memory store; this file is a review view and is regenerated on approval",
                 "",
                 "| # | Day | Exercise | Action | Plan | Why | Evidence |",
                 "|---|-----|----------|--------|------|-----|----------|"]
        for it in plan["items"]:
            ev = "; ".join(e["ref"] for e in it["evidence"]) or "-"
            why = it["rationale"].replace("|", "/")
            day = (it.get("day_label") or "-").replace("|", "/")
            lines.append(f"| {it['position']} | {day} | {it['exercise_name']} | {it['action']} | {_fmt_plan(it)} | {why} | {ev} |")
        lines += ["", "Evidence texts:"]
        for it in plan["items"]:
            for e in it["evidence"]:
                lines.append(f"- `{e['ref']}` {e['text'].replace('|', '/')}")
        lines += ["", "Pain or injury is never judged by this program. If you feel pain, rest and see a qualified "
                      "professional.", END]
        return "\n".join(lines)

    def _export_markdown(self, user_id: str, plan: dict, cycle: dict, user_dir: Path) -> dict:
        generated = self._generated_markdown(user_id, plan, cycle)
        sha = sha256_text(generated)
        path = user_dir / "current_plan.md"
        if self._already_exported(user_id, plan["plan_id"], "markdown", sha) and path.exists():
            return {"path": str(path), "status": "skipped_duplicate"}
        self.faults.check("plan_writer")
        sidecar = False
        if path.exists():
            existing = path.read_text(encoding="utf-8")
            if BEGIN in existing and END in existing:
                head, rest = existing.split(BEGIN, 1)
                _, tail = rest.split(END, 1)
                content = head + generated + tail
            else:
                path = user_dir / "current_plan.generated.md"
                content, sidecar = generated + "\n", True
        else:
            content = generated + "\n\n" + MANUAL_HEADING + "\n\n(write your own notes here)\n"
        self._atomic_write(path, content.encode("utf-8"))
        self._register(user_id, plan["plan_id"], "markdown", str(path), sha)
        return {"path": str(path), "status": "written", "sidecar": sidecar}

    # ------------------------------------------------------------------ excel --------------------------
    def _export_excel(self, user_id: str, plan: dict, cycle: dict, user_dir: Path) -> dict:
        path = user_dir / "liftpilot_plan.xlsx"
        sha = sha256_text(jdumps([plan["plan_id"], plan["decided_at"],
                                  [[i["exercise_id"], i["action"], i["weight_kg"], i["sets"], i["target_reps"],
                                    i["rationale"]] for i in plan["items"]]]))
        if self._already_exported(user_id, plan["plan_id"], "excel", sha) and path.exists():
            return {"path": str(path), "status": "skipped_duplicate"}
        self.faults.check("plan_writer")
        wb = load_workbook(path) if path.exists() else Workbook()
        if "Sheet" in wb.sheetnames and len(wb.sheetnames) == 1 and not path.exists():
            wb.remove(wb["Sheet"])
        # Current Plan: regenerated every time
        if "Current Plan" in wb.sheetnames:
            del wb["Current Plan"]
        cur = wb.create_sheet("Current Plan", 0)
        cur.append(["LiftPilot plan", f"#{plan['plan_id']}", f"cycle {cycle['cycle_no']}", f"as of {plan['as_of']}",
                    f"approved {plan['decided_at']}"])
        cur.append([])
        cur.append(["#", "Day", "Exercise", "Action", "Sets", "Reps", "Weight (kg)", "Why", "Evidence"])
        for it in plan["items"]:
            cur.append([it["position"], safe_cell(it.get("day_label") or ""), safe_cell(it["exercise_name"]),
                        it["action"], it["sets"], it["target_reps"],
                        it["weight_kg"], safe_cell(it["rationale"]),
                        safe_cell("; ".join(e["ref"] for e in it["evidence"]))])
        # Plan History: upsert by (plan_id, exercise_id); never touch the 'My notes' column
        if "Plan History" not in wb.sheetnames:
            hist = wb.create_sheet("Plan History")
            hist.append(HISTORY_HEADERS)
        hist = wb["Plan History"]
        existing = {(row[0].value, row[1].value): row[0].row for row in hist.iter_rows(min_row=2)}
        for it in plan["items"]:
            key = (plan["plan_id"], it["exercise_id"])
            values = [plan["plan_id"], it["exercise_id"], cycle["cycle_no"], plan["as_of"], it["action"],
                      safe_cell(_fmt_plan(it)), safe_cell(it["rationale"]),
                      safe_cell("; ".join(e["ref"] for e in it["evidence"]))]
            if key in existing:
                r = existing[key]
                for col, v in enumerate(values, start=1):          # columns 1..8 only; column 9 = My notes
                    hist.cell(row=r, column=col, value=v)
            else:
                hist.append(values + [None])
        # My Notes: created once, never modified by the program
        if "My Notes" not in wb.sheetnames:
            notes = wb.create_sheet("My Notes")
            notes.append(["Your notes - LiftPilot never edits this sheet."])
        tmp = path.with_suffix(".tmp.xlsx")
        wb.save(tmp)
        os.replace(tmp, path)
        self._register(user_id, plan["plan_id"], "excel", str(path), sha)
        return {"path": str(path), "status": "written"}

    # ------------------------------------------------------------------ helpers ------------------------
    def _already_exported(self, user_id: str, plan_id: int, kind: str, sha: str) -> bool:
        return self.db.one("SELECT 1 FROM export_registry WHERE user_id=? AND plan_id=? AND kind=? AND content_sha=?",
                           (user_id, plan_id, kind, sha)) is not None

    def _register(self, user_id: str, plan_id: int, kind: str, path: str, sha: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO export_registry(user_id,plan_id,kind,path,content_sha,created_at) "
                        "VALUES (?,?,?,?,?,?)", (user_id, plan_id, kind, path, sha, utc_now()))
        self.log.log("memory_write", "export.register", user_id=user_id,
                     detail={"plan_id": plan_id, "kind": kind, "path": Path(path).name},
                     idempotency_key=f"export:{plan_id}:{kind}:{sha[:12]}")

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except OSError as exc:
            raise TransientToolError(f"could not write {path.name}: {exc}") from exc
