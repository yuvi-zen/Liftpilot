"""Builds docs/proposal_one_page.docx (+ pdf if LibreOffice is available). Student details come from docs/student.json."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

HERE = Path(__file__).resolve().parent
stu = json.loads((HERE / "student.json").read_text(encoding="utf-8"))

doc = Document()
s = doc.sections[0]
s.page_width, s.page_height = Cm(21.0), Cm(29.7)
s.left_margin = s.right_margin = Cm(1.5)
s.top_margin = s.bottom_margin = Cm(1.2)
n = doc.styles["Normal"]
n.font.name, n.font.size = "Calibri", Pt(8.3)
n.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
n.paragraph_format.space_after = Pt(0)
n.paragraph_format.line_spacing = 1.0

p = doc.add_paragraph()
r = p.add_run("LiftPilot: persistent gym-progression agent. One-page proposal")
r.bold, r.font.size = True, Pt(13)
r.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
p = doc.add_paragraph()
p.add_run(f"{stu['name']} ({stu['student_id']}) | {stu['course']} | individual assignment").font.size = Pt(8.5)
p.paragraph_format.space_after = Pt(3)

ROWS = [
    ("User and recurring problem",
     "A recreational lifter (3 sessions/week) who must decide every cycle what to do next: add weight, repeat, deload, swap or ask. Good decisions need history that is "
     "easily forgotten (failed lift, missed session, equipment, pain). Chat advice forgets it; this agent remembers it."),
    ("Sample inputs",
     "Once: profile.json (goal, days/week, equipment, starting weights, 5-exercise program) and catalogue.csv (12 exercises, increments, equipment). "
     "Each cycle: only the new log.csv (date, exercise, set, reps, weight, difficulty 1-5, status done/missed, note). Later: corrections such as 'no barbell'."),
    ("Expected actions and outputs",
     "Per exercise one of progress / repeat / deload / swap / ask, shown as the next workout with the last 3 sessions as evidence and the reason. Saved only after approval; "
     "exported to current_plan.md and liftpilot_plan.xlsx. Pain or injury: lift withheld, advise rest and a qualified professional, no medical judgement."),
    ("Architecture",
     "One coordinator with a checkpointed loop (ingest, compute, decide, propose, approve, export). Python computes volume, e1RM and the set of allowed actions; "
     "the LLM (Groq, Pydantic-validated JSON, key in .env) picks one allowed action per exercise; invalid output gets one repair, then a conservative fallback."),
    ("Tools (4)",
     "log_reader (local evidence: CSV/JSON validation, SHA-256, caps, note screening); calculator (e1RM, volume, progression and deload maths, allowed actions); "
     "SQLite memory store (persistent reads and writes); plan_writer (Markdown + Excel that never overwrite manual notes)."),
    ("Memory schema (SQLite is authoritative)",
     "Working state: cycles.state_json (<= 8 KB) + pending_questions. Long-term: versioned profile and equipment (current/superseded), plans + items, approvals, exercise outcomes "
     "(incl. failed lifts), sessions (incl. missed), safety holds. Source knowledge: source_documents (hash), catalogue, set logs. Audit: action_log, llm_calls, export_registry. "
     "All rows carry user_id, timestamps and source references. No vector DB: the facts are exact."),
    ("Approval boundaries",
     "The user approves the baseline, every plan, equipment/profile changes and hold releases. The LLM can only choose among Python-allowed actions and has no approve or write tool. "
     "Instructions inside logs or notes are untrusted data and cannot change permissions or plans. Excel is a view; manual notes are preserved."),
    ("Minimum demonstration",
     "5 exercises, 3 cycles, 1 missed session, 1 failed lift leading to deload or swap, 1 approved equipment change, full process restart after cycle 2, cycle 3 given only the new log; "
     "isolation between users; idempotent re-import by file hash; memory ON vs OFF on 3 cases; tool-failure retry; planted-instruction test."),
    ("What changes in run 2 and 3 because it remembers",
     "Run 2: a failed bench (5/4/3 at 52.5 kg) and a missed session turn 'progress everything' into bench deload to 47.5 kg and 'repeat' for the rest, citing both events. "
     "Run 3 (after restart, new log only): the approved 'no barbell' correction swaps squat, bench and row, and the swapped bench starts from the last successful weight, not the failed one."),
    ("Implementation plan",
     "1 schema, tools and action log; 2 coordinator and approvals; 3 LLM layer with validation and fallback; 4 CLI and exports; 5 tests; 6 scenario harness (10+ scenarios, expectations written first); "
     "7 memory ON/OFF comparison and metrics; 8 report, demo script, viva notes. Python 3.13, SQLite, pydantic 2.13.5, openpyxl 3.1.5, Groq llama-3.3-70b-versatile."),
]

t = doc.add_table(rows=0, cols=2)
t.style = "Table Grid"
t.autofit = False
lay = OxmlElement("w:tblLayout"); lay.set(qn("w:type"), "fixed"); t._tbl.tblPr.append(lay)
for k, v in ROWS:
    cells = t.add_row().cells
    cells[0].text = ""
    rr = cells[0].paragraphs[0].add_run(k)
    rr.bold = True
    tcPr = cells[0]._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd"); shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), "DCE6F1"); tcPr.append(shd)
    cells[1].text = v
widths = (3.4, 14.6)
for i, gc in enumerate(t._tbl.tblGrid.findall(qn("w:gridCol"))):
    gc.set(qn("w:w"), str(int(widths[i] * 567)))
for row in t.rows:
    for i, w in enumerate(widths):
        row.cells[i].width = Cm(w)
out = HERE / "proposal_one_page.docx"
doc.save(out)
print("saved", out)
if shutil.which("soffice"):
    subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(HERE), str(out)], check=True, capture_output=True, timeout=180)
    print([l for l in subprocess.run(["pdfinfo", str(HERE / "proposal_one_page.pdf")], capture_output=True, text=True).stdout.splitlines() if l.startswith("Pages")])
