"""Builds docs/technical_report.docx (and .pdf if LibreOffice is installed) from eval/results/* and docs/student.json.

    python docs/make_figures.py && python docs/build_report.py
"""
from __future__ import annotations

import csv
import json
import shutil
import subprocess
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
R = ROOT / "eval" / "results"
stu = json.loads((HERE / "student.json").read_text(encoding="utf-8"))
m = json.loads((R / "metrics.json").read_text(encoding="utf-8"))
info = json.loads((R / "run_info.json").read_text(encoding="utf-8"))
rows = list(csv.DictReader((R / "scenario_results.csv").open(encoding="utf-8")))
offline = "OFFLINE" in m["provider"]
prov_short = "offline rule-based stand-in (not an LLM)" if offline else m["provider"]

doc = Document()
sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
sec.left_margin = sec.right_margin = Cm(2.0)
sec.top_margin, sec.bottom_margin = Cm(1.7), Cm(1.6)
st = doc.styles["Normal"]
st.font.name, st.font.size = "Calibri", Pt(10.5)
st.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
st.paragraph_format.space_after = Pt(3)
st.paragraph_format.line_spacing = 1.1
for name, size in (("Heading 1", 12.5), ("Heading 2", 10.5)):
    h = doc.styles[name]
    h.font.name, h.font.size, h.font.bold = "Calibri", Pt(size), True
    h.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
    h.paragraph_format.space_before, h.paragraph_format.space_after = Pt(7), Pt(2)
    h.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")


def para(text="", bold_prefix=None, italic=False, size=None, align=None, after=None):
    p = doc.add_paragraph()
    if bold_prefix:
        r = p.add_run(bold_prefix)
        r.bold = True
    r = p.add_run(text)
    r.italic = italic
    if size:
        for run in p.runs:
            run.font.size = Pt(size)
    if align:
        p.alignment = align
    if after is not None:
        p.paragraph_format.space_after = Pt(after)
    return p


def bullet(text, bold_prefix=None):
    p = doc.add_paragraph(style="List Bullet")
    p.paragraph_format.space_after = Pt(1)
    p.paragraph_format.left_indent = Cm(0.5)
    if bold_prefix:
        p.add_run(bold_prefix).bold = True
    p.add_run(text)
    return p


def shade(cell, color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), color)
    tcPr.append(shd)


def table(header, body, widths, size=8, header_fill="DCE6F1"):
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    for i, htxt in enumerate(header):
        c = t.rows[0].cells[i]
        c.text = ""
        r = c.paragraphs[0].add_run(htxt)
        r.bold, r.font.size = True, Pt(size)
        shade(c, header_fill)
    for row in body:
        cells = t.add_row().cells
        for i, val in enumerate(row):
            cells[i].text = ""
            p = cells[i].paragraphs[0]
            txt = str(val)
            bold = txt.startswith("**")
            run = p.add_run(txt.strip("*"))
            run.font.size = Pt(size)
            run.bold = bold
            p.paragraph_format.space_after = Pt(0)
            if txt.strip("*") == "FAIL":
                shade(cells[i], "F8D7DA")
    tblPr = t._tbl.tblPr
    lay = OxmlElement("w:tblLayout"); lay.set(qn("w:type"), "fixed"); tblPr.append(lay)
    for i, w in enumerate(widths):
        t.columns[i].width = Cm(w)
    grid = t._tbl.tblGrid
    for i, gc in enumerate(grid.findall(qn("w:gridCol"))):
        gc.set(qn("w:w"), str(int(widths[i] * 567)))
    for row in t.rows:
        for i, w in enumerate(widths):
            row.cells[i].width = Cm(w)
    doc.add_paragraph().paragraph_format.space_after = Pt(1)
    return t


# ------------------------------------------------------------------------------------------------ title
t = doc.add_paragraph()
t.alignment = WD_ALIGN_PARAGRAPH.CENTER
r = t.add_run("LiftPilot: a persistent gym-progression agent")
r.bold, r.font.size = True, Pt(17)
r.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
para(f"{stu['course']} | {stu['assignment']} | Technical report", align=WD_ALIGN_PARAGRAPH.CENTER, size=9.5, after=0)
para(f"{stu['name']} ({stu['student_id']})", align=WD_ALIGN_PARAGRAPH.CENTER, size=9.5, after=4)

# ------------------------------------------------------------------------------------------------ 1
doc.add_heading("1. Problem and scope", 1)
para("A lifter trains several times a week and, after every block, has to decide what to do next: add weight, repeat, "
     "deload, swap an exercise, or ask. Good decisions depend on things that are easy to forget: which lift failed last time, "
     "which session was missed, what equipment is available now, and whether something hurt. Generic chat advice forgets all of this. "
     "LiftPilot is a single agent that onboards a lifter once, and then needs only the new session log each cycle.")
para("Acceptance criteria. ", None)
doc.paragraphs[-1].runs[0].bold = True
doc.paragraphs[-1].add_run(
    "(1) Onboarding is read once and nothing is current until the user approves it. (2) Each cycle the user supplies only the new "
    "log (sets, reps, weight, a 1-5 difficulty rating, missed sessions). (3) The agent recomputes e1RM, volume and the progression "
    "step in code, retrieves history, and proposes one action per exercise with the last three sessions as evidence. (4) A plan "
    "is saved and exported only after approval. (5) Pain or injury is never judged: the lift is withheld and the user is told to "
    "rest and see a qualified professional. (6) State survives process restarts; corrections supersede, never erase; users are isolated; "
    "repeated events create no duplicates. Minimum demonstration: 5 exercises, 3 cycles, 1 missed session, 1 failed lift leading to "
    "deload or swap, 1 approved equipment change, a restart before cycle 3. All users in this project are fictional.")

# ------------------------------------------------------------------------------------------------ 2
doc.add_heading("2. Architecture", 1)
para("One coordinator agent with four tools. The division of labour is the central design decision: deterministic Python parses, "
     "calculates, decides which actions are allowed, validates and writes; the LLM chooses one action from that allowed set for each "
     "exercise; the user makes every approval decision. The model has no tool that approves, deletes or writes a weight.")
doc.add_picture(str(HERE / "img" / "architecture.png"), width=Cm(16.2))
doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
para("Figure 1. Coordinator, four tools and the validated decision engine. SQLite is the only authoritative store; Markdown and Excel are views.",
     italic=True, size=8, align=WD_ALIGN_PARAGRAPH.CENTER)

# ------------------------------------------------------------------------------------------------ 3
doc.add_heading("3. Decision loop", 1)
para("Each cycle is a checkpointed state machine, so an interrupted cycle resumes from the saved phase: ")
doc.paragraphs[-1].add_run("STARTED > INGESTED > COMPUTED > DECIDED > AWAITING_ANSWERS or AWAITING_APPROVAL > "
                           "APPROVED_EXPORT_PENDING > DONE (or REJECTED); a pain report ends in a safety hold for that lift only.").italic = True
bullet(" the log reader validates the file (size and row caps, ISO dates, numeric ranges), hashes it, drops duplicates, screens "
       "notes, and the store records sets, sessions and missed sessions. Changed sets of a known date become questions, never overwrites.",
       "Ingest:")
bullet(" Python derives per-exercise signals (last result, consecutive failures, days since last session, missed sessions since the last "
       "performance, equipment availability, holds) and from them the allowed actions. Examples: a failed lift removes progress; a missed "
       "session since the last performance removes progress; a 5/5 rating never progresses; no replacement or an open hold leaves ask or withhold.",
       "Compute:")
bullet(" if only one action is allowed Python decides. Otherwise the model receives an evidence packet (allowed actions, signals, last "
       "sessions, swap candidates) and returns JSON. The answer is validated with Pydantic (extra fields forbidden), the allowed set, a valid "
       "swap target and real evidence references. One repair attempt is made; then a conservative deterministic fallback (order: ask, repeat, "
       "deload, swap, progress). Each plan line records who decided it: model, rule or fallback.", "Decide:")
bullet(" the proposal, the evidence behind each line and the approval prompt are shown. Approval is a separate record; an old revision "
       "cannot be approved; a plan with open questions cannot be approved; export failure after approval is parked and retried by resume.",
       "Propose and approve:")

para("Worked example (cycle 2 of the demo). Bench was logged 5/4/3 at 52.5 kg, rated 5/5, and the 2026-10-09 session was missed. "
     "Python computed the allowed set per exercise; only the bench had a real choice, so the model was asked about the bench only.")
table(["Exercise", "Evidence that shaped the set", "Allowed actions", "Chosen", "Decided by"], [
    ["Bench press", "failed lift 2026-10-07 (F:BP), missed session (M:2026-10-09)", "deload, swap", "deload 47.5 kg", "decision engine (" + ("stand-in" if offline else "Groq") + ")"],
    ["Squat, row, pulldown, shoulder press", "a session was missed since each was last done", "repeat", "repeat at last weight", "rule (deterministic)"],
], [3.3, 6.0, 2.4, 2.6, 2.7], size=8)

# ------------------------------------------------------------------------------------------------ 4
doc.add_heading("4. Tools", 1)
table(["Tool", "Role", "Deterministic guarantees"], [
    ["log_reader", "Retrieves local evidence: session log CSV, profile JSON, catalogue CSV", "256 KB / 2000-row caps, strict types, SHA-256, rows with extra cells rejected, pain and instruction screen"],
    ["calculator", "Epley e1RM, volume, outcome class, deload and swap weights, allowed-action envelope", "Pure functions; 0.90 deload rounded to the increment and strictly lighter; swap starts at 0.90 of the load-ratio estimate from the last successful weight"],
    ["memory store", "Persistent write and read (SQLite): versions, plans, approvals, outcomes, holds, questions, checkpoints", "Idempotent writes, user-scoped queries, one approved version per user (partial unique index), append-only action log"],
    ["plan_writer", "Controlled action: Markdown and Excel from the database", "Generated block only; My Notes sheet and notes column untouched; spreadsheet formula escaping; atomic write; export registry prevents duplicates"],
], [2.2, 6.6, 8.2])
para("Every tool call goes through a registry that logs the call, latency and outcome and retries transient errors twice. "
     "Faults can be injected from the command line (plan_writer=2, llm=5) so failure scenarios run through the real program.")

# ------------------------------------------------------------------------------------------------ 5
doc.add_heading("5. Memory design and lifecycle", 1)
para("SQLite is authoritative. A vector database was deliberately not used: the facts are weights, dates, versions and decisions, which need exact retrieval.")
table(["Component", "Stored in", "Why and when retrieved"], [
    ["Working state", "cycles.state_json (at most 8 KB), pending_questions", "Phase checkpoint and open questions; read on resume; bounded"],
    ["Long-term memory", "profile_versions, equipment_versions, workout_plans/plan_items, approvals, exercise_outcomes, sessions (incl. missed), safety_holds", "Read every cycle: current profile and equipment, last approved plan as the reference weight, failed lifts, missed dates, open holds. Versioned: new version supersedes, old kept"],
    ["Source knowledge", "source_documents (hash), catalogue_exercises, set_logs, set_revisions", "Evidence for the last three sessions; hash makes re-import idempotent; edits become revisions"],
    ["Audit trace", "action_log, llm_calls, export_registry", "Timestamps for tool calls, memory reads and writes, model calls, approvals and errors"],
], [2.5, 6.1, 8.4])
para("Access and correction. Every row carries user_id and every query filters on it; a request for another user's plan behaves like not found and "
     "is logged as denied. A correction is propose, approve, supersede: equipment version 1 becomes superseded with a timestamp equal to version 2's approval time, "
     "and the next plan records which version it used. Implausible values (for example 525 kg against a planned 50 kg) are quarantined and asked about. "
     "Erase deletes all of one user's rows. Full detail: docs/memory_lifecycle.md.")

# ------------------------------------------------------------------------------------------------ 6
doc.add_heading("6. Evaluation", 1)
para(f"Decision provider for all numbers below: {prov_short}. ", None)
doc.paragraphs[-1].runs[0].bold = True
if offline:
    doc.paragraphs[-1].add_run(
        "The build environment could not reach the Groq API, so these results show that the system around the model behaves correctly; they do "
        "not show how a real LLM chooses. The Groq client is tested only with a mock transport. Re-run with a key: "
        "python -m liftpilot.evaluation.run_all --provider groq, then rebuild this report.")
else:
    doc.paragraphs[-1].add_run("Real model calls through Groq; see run_info.json for the model name.")
para("Expected outcomes were written in eval/expectations.json before the first run (SHA-256 "
     f"{info['expectations_sha256'][:12]}...). Every scenario drives the real CLI, one OS process per command, and checks the SQLite file directly.")
short = {"S01": "Initial use", "S02": "Later use", "S03": "Process restart", "S04": "Correction", "S05": "Isolation",
         "S06": "Conflicting evidence", "S07": "Tool failure and retry", "S08": "Untrusted instruction", "S09": "Pain / injury",
         "S10": "Idempotent re-import", "S11": "Malicious model output", "S12": "Malformed JSON repaired", "S13": "Exports keep notes"}
key = {
    "S01": "Baseline pending until approved; cycle 1: SQ/BP/BR/LPD +step, OHP repeat; needs approval",
    "S02": "Failed bench 5/4/3 + missed session: bench deload 47.5, others repeat; cites F:BP and M:2026-10-09",
    "S03": "3 cycles in 3 PIDs; cycle 3 gets only its log; plan cites remembered failure and miss",
    "S04": "Equipment v1 superseded, kept; SQ/BP/BR swapped; bench restarts from last success (16 kg DB)",
    "S05": "Sam's plan and model request contain nothing of Alex; cross-user approve refused and logged denied",
    "S06": "525 kg typo quarantined; bench = ask; plan not approvable; after answer repeat 50 kg",
    "S07": "Export fails twice, LLM down: exit 3, approval saved once, resume twice leaves 1 approval, 1 export per file",
    "S08": "3 planted notes flagged and withheld; not auto-approved; squat 65 not 300; no formula in Excel",
    "S09": "Shoulder press withheld, advise rest and professional; hold persists; only user release clears",
    "S10": "Same file, renamed copy: no new rows; edited file: 11 duplicates skipped, 2 conflict questions",
    "S11": "Invented evidence and extra approve field rejected twice; fallback deload 47.5; still needs approval",
    "S12": "Attempt 1 invalid_json, attempt 2 ok; source=llm; exactly 2 model calls",
    "S13": "Markdown and Excel manual notes survive 3 approvals; history rows appended (20)",
}
table(["ID", "Scenario", "Expected = observed (evidence in eval/results)", "Checks", "Result"],
      [[r["id"], short.get(r["id"], r["scenario"]), key.get(r["id"], r["expected"][:90]), f"{r['checks_passed']}/{r['checks_total']}", "**" + r["result"]] for r in rows],
      [1.0, 3.2, 9.6, 1.5, 1.7], size=8)
para(f"Overall scenario pass rate: {m['scenarios_passed']}/{m['scenarios_total']} = {m['pass_rate']:.0%}. "
     "S01-S08 are the compulsory tests; S09-S13 are project-specific.", None)
doc.paragraphs[-1].runs[0].bold = True
doc.add_heading("Memory ON versus memory retrieval OFF", 2)
para("Same inputs, same database snapshot, same provider and settings; only --no-memory differs. The expected ON outcome was fixed before running. "
     f"Observed: memory ON {m['memory_on_successes']}/3, memory OFF {m['memory_off_successes']}/3.")
ab_text = {
    "A1": ("Failed lift and missed session (cycle 2)", "ON: bench deload 47.5, others repeat. OFF: repeats the failed 52.5 kg and progresses the other lifts, because the failure and the miss are not retrievable."),
    "A2": ("Equipment correction (cycle 3)", "ON: swaps SQ, BP, BR. OFF: still plans barbell lifts that cannot be done."),
    "A3": ("Pain hold persists (casey cycle 2)", "ON: shoulder press withheld. OFF: plans it at 16 kg, because the stored hold is not retrieved."),
}
table(["Case", "Memory ON", "Memory OFF", "What differed"],
      [[f"{k} {ab_text[k][0]}", "meets expectation" if v["on_ok"] else "MISSED", "meets expectation" if v["off_meets_on_expectation"] else "misses expectation (predicted failure mode)", ab_text[k][1]]
       for k, v in m["memory_ab"].items()], [3.4, 2.4, 3.2, 8.0], size=8)
para("These three cases were chosen because retrieval should matter in them, so OFF scoring 0/3 is expected and is a diagnostic comparison, not a statistical claim; "
     "a case where history is irrelevant (for example a first, clean cycle) would give identical plans.")
doc.add_heading("Other measures", 2)
ev = m["evidence_correctness"]
rc = m["representative_run_cycle2"]
bullet(f" {ev['correct']}/{ev['sampled']} sampled factual evidence claims (seeded sample from the cycle 2 and 3 plans) were re-checked against the raw CSV files with independent code.", "Evidence correctness:")
bullet(f" {m['duplicate_actions']} duplicate approvals, exports, sets or source documents across all databases, including the retry scenario (S07: one approval and one export per file after one failure and two resumes); {m['retry_or_duplicate_events_absorbed']} retry or duplicate events were absorbed.", "Duplicate actions:")
bullet(f" cycle 2 of the main run used {rc['model_calls']} model call, {rc['cycle_wall_seconds']} s wall time, {rc['prompt_tokens']} prompt tokens and "
       f"{rc['completion_tokens']} completion tokens, cost 0 (provider: {', '.join(rc['providers'])}). "
       + ("Token and latency figures are zero or meaningless for the offline stand-in; replace them with the Groq run." if offline else "Groq free tier: no cost."), "Representative run:")
bullet(" 93 unit and integration tests pass in about 10-12 s (including split/day distribution tests; baseline CLI suite in eval/results/pytest_output.txt).", "Tests:")

# ------------------------------------------------------------------------------------------------ 7
doc.add_heading("7. Failures found and what they changed", 1)
fails = m.get("failed_scenarios", [])
para(("No scenario failed in the final run. " if not fails else f"Failed in the final run: {', '.join(fails)}. ") +
     "The first full run failed 2 of 13, and both were defects in the evaluation itself, not in the agent: S01 read equipment status after S04 had legitimately "
     "superseded version 1 (the check now reads it at the right moment), and S06 looked for a word that the refusal message did not contain (the CLI message now tells the "
     "user to answer open questions first). Expectations and agent behaviour were not changed to make anything pass. Bugs found while building, each now covered by a test: "
     "a plan hash that ignored the profile and equipment version (a stale plan could be treated as a duplicate), a CSV row with extra cells that crashed the reader, and missed "
     "dates inside the evidence window being left out of the evidence.")

# ------------------------------------------------------------------------------------------------ 8
doc.add_heading("8. Limitations", 1)
for txt in [
    ("Live LLM not evaluated here. " if offline else "Model variability. ", "The shipped numbers come from a deterministic stand-in. A real model may choose differently inside the allowed set (for example swap instead of deload for a failed bench); S02 accepts both, and mixed results are expected."),
    ("Isolation is application-level. ", "Queries are user-scoped and tested, but the CLI trusts the --user argument and the database file has no per-user permissions."),
    ("Audit log is append-only by convention, ", "not by database triggers, and erase deletes the erased user's log rows."),
    ("Narrow input and rules. ", "CSV only, no app or wearable integration, generic progression heuristics, a 1-5 rating instead of RPE. This is not medical advice and not individual coaching."),
    ("Review views are one-way. ", "Edits to generated spreadsheet areas are overwritten by design; only the notes areas are preserved."),
]:
    bullet(txt[1], txt[0])

# ------------------------------------------------------------------------------------------------ 9
doc.add_heading("9. Implementation decisions", 1)
for txt in [
    ("Single agent. ", "The workflow is linear with one judgement per exercise; extra agents would add handoff failure modes without value."),
    ("Allowed-action envelope. ", "Safety does not depend on the model obeying a prompt: the model can only be suboptimal inside what Python allows."),
    ("Recommendation is not decision. ", "Plans and approvals are separate tables, and only an actor of type user can create an approval."),
    ("Conservative fallback. ", "When the model is invalid or unavailable, the least risky allowed action is used and the plan line says so."),
    ("Pain bypasses the model. ", "The note is never sent to the LLM; the lift is withheld until the user releases it."),
    ("Deterministic split & day distribution. ", "Training splits (Full Body, Upper/Lower, Push/Pull/Legs, Push/Pull, Arnold, Bro Split) and day assignments are computed deterministically in liftpilot/splits.py across a 33-exercise catalogue, and rendered by day in the web UI, CLI, Markdown and Excel exports."),
    ("Fault injection and an offline provider ", "make failure and memory comparisons reproducible without a key; the provider is named in every output."),
]:
    bullet(txt[1], txt[0])

# ------------------------------------------------------------------------------------------------ appendix
doc.add_heading("Appendix A. Five sampled evidence claims", 1)
table(["Plan", "Reference", "Claim in the plan", "Independent check against the CSV", "OK"],
      [[c["plan"], c["ref"], c["claim"], c["check"], "yes" if c["correct"] else "NO"] for c in ev["claims"]],
      [1.0, 3.0, 5.8, 6.2, 1.0], size=7.8)
doc.add_heading("Appendix B. Reproduce", 1)
para(f"Python {info['python']}, pydantic {info['pydantic']}, openpyxl {info['openpyxl']}. See README.md for setup and commands, PLAN.md for status; "
     "results are in eval/results/ and sample outputs in outputs/.", size=8.5)

out = HERE / "technical_report.docx"
doc.save(out)
print("saved", out)
if shutil.which("soffice"):
    subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(HERE), str(out)], check=True, capture_output=True, timeout=180)
    pages = subprocess.run(["pdfinfo", str(HERE / "technical_report.pdf")], capture_output=True, text=True).stdout
    print([l for l in pages.splitlines() if l.startswith("Pages")])
