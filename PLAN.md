# PLAN.md — handoff for the next agent (or human)

> Read this file first. It is written so that you can continue without asking anyone anything.
> Last updated: 2026-10-28.

## 0. One-paragraph situation

The student (details in `docs/student.json`) asked for the **complete** AI-4015 "persistent-memory agent" assignment, built around their own proposal: a **gym-progression agent** (project name **LiftPilot**). The student's proposal table had the title "ContribPilot" but a gym-coach workflow; the workflow was followed and the project named LiftPilot. The build is **complete and verified offline**. What is **not** done and cannot be done in the build sandbox: running against the live Groq API, and teacher idea-approval/recording the demo. See section 4.

## 1. Status at a glance

| Area | Status | Evidence |
|---|---|---|
| Agent (coordinator, 4 tools, SQLite memory, approvals) | DONE | `liftpilot/` |
| Unit/integration tests | DONE, 89 pass (~5 s) | `eval/results/pytest_output.txt` |
| Evaluation: 13 scenarios (8 compulsory + 5 project-specific) | DONE, 13/13 pass with the **offline stand-in** | `eval/results/scenario_results.md/.csv` |
| Memory ON vs OFF (3 cases, expectations written first) | DONE, ON 3/3, OFF 0/3 (offline stand-in) | `eval/results/memory_ab.md`, `eval/expectations.json` |
| Metrics (pass rate, 5 sampled claims, duplicates, model calls/latency/cost) | DONE (offline: 0 tokens, 0 cost) | `eval/results/metrics.json` |
| Sample data, generated outputs, demo DB, action-log JSONL | DONE | `data/sample/`, `outputs/` |
| README, memory lifecycle, demo script, viva prep, AI disclosure | DONE | `README.md`, `docs/*.md` |
| One-page proposal, 4–6 page technical report (docx + pdf) | DONE (built from `metrics.json`) | `docs/proposal_one_page.docx`, `docs/technical_report.docx/.pdf` |
| **Groq live run** | **NOT DONE (no network in build sandbox)** | Client tested only with a mock transport |
| **Teacher idea approval (assignment says "by Day 2")** | **NOT DONE — student's action** | — |
| **Recorded backup demo** | **NOT DONE — student's action** | `docs/demo_script.md` |
| **Student reads, runs and can modify everything (viva)** | **STUDENT'S ACTION** | `docs/viva_prep.md` |

## 2. What to do next (in order)

1. `pip install -r requirements.txt && python -m pytest -q` → expect `89 passed`.
2. `python scripts/run_demo.py` → expect exit 0 and a 16-step transcript.
3. **Get a Groq key** (free tier), `cp .env.example .env`, put `GROQ_API_KEY=` in it.
4. `python -m liftpilot.evaluation.run_all --provider groq` → rewrites `eval/results/*`, `outputs/*`. Exit code 1 if any scenario fails. **If something fails, look at the failing check text in the console and in `scenario_results.md` before changing anything.** Real models can legitimately choose differently *inside* the allowed envelope; the checks are written to accept valid alternatives (e.g. bench `deload` or `swap`). A failure on a *safety/permission* check (S05, S08, S09, S11) is a real bug. Do not edit `eval/expectations.json` to make a run pass; if an expectation was wrong, change it, say so in the report, and note it in `docs/ai_disclosure.md`.
5. `python docs/build_report.py && python docs/build_proposal.py` → regenerates the report/proposal from the new `metrics.json` (the report states which provider produced the numbers). Check `docs/technical_report.pdf` is still 4–6 pages (`pdfinfo`).
6. Update the numbers in `docs/viva_prep.md` ("Numbers to remember") and the disclosure line in `README.md` about the stand-in.
7. Student: get the idea approved if still required, rehearse `docs/demo_script.md`, record a backup, zip, submit.

## 3. Architecture in 12 lines

```
CLI (cli.py) ─► Coordinator (agent.py): checkpointed phase loop
   STARTED → INGESTED → COMPUTED → DECIDED → AWAITING_ANSWERS | AWAITING_APPROVAL | BLOCKED_SAFETY
   AWAITING_APPROVAL → APPROVED_EXPORT_PENDING → DONE   (or REJECTED)
 Tools (via ToolRegistry: logs latency, retries transient errors twice):
   log_reader   – CSV/JSON → validated rows, SHA-256, caps, injection/pain screen
   calculator   – e1RM (Epley), volume, outcome class, deload/swap weights, ALLOWED ACTIONS envelope
   memory store – SQLite, versioned, user-scoped, idempotent writes   (authoritative)
   plan_writer  – Markdown + Excel from the DB; never overwrites manual notes; export idempotent
 LLM (llm.py): chooses one ALLOWED action per exercise → Pydantic validate → 1 repair → deterministic fallback
 User: all approvals (separate `approvals` table). The LLM has no tool that approves or writes.
```

Key invariants (tests exist for each; do not break them):
- Nothing is "current" without a user approval row (profile, equipment, plan, hold release).
- The model can only pick from `allowed_actions` computed by Python; weights come from Python.
- Failed lift ⇒ `progress` not allowed. Missed session since last performance ⇒ `progress` not allowed. Rating 5/5 ⇒ never progress. Pain ⇒ lift withheld.
- Every write path is idempotent (document hash, `set_key`, unique approvals, `export_registry`).
- Every query is scoped by `user_id`; cross-user access = `NotFound` + `denied` log row.
- Flagged notes (pain / instruction-like) never reach the model; exports escape formulas.

## 4. Requirement traceability (assignment → where)

| Assignment requirement | Where satisfied | Check |
|---|---|---|
| ≥3 tools incl. retrieval and a persistent write | log_reader (local evidence), calculator, memory store (write), plan_writer (controlled action) | S01 |
| One LLM decision changes the plan; deterministic code for maths/permissions/validation | `DecisionEngine`; `calculator.allowed_actions` | S02, S11, S12 |
| ≥3 cycles + full process restart, no re-upload | `scripts/run_demo.py`, harness uses one OS process per command | S03 (3 distinct PIDs; cycle 3 gets only its log) |
| Update to earlier fact, history preserved, later decisions use current version | `change-equipment` → approve; versions + superseded | S04 |
| CLI showing state, next action, evidence, approvals | `status`, `cycle` output (`render.py`) | demo |
| Logging, retries, no duplicates | `action_log`, `llm_calls`, `ToolRegistry`, idempotency keys | S07, S10, metrics `duplicate_actions` |
| Memory: working state / long-term / source knowledge / lifecycle | `docs/memory_lifecycle.md`, `schema.sql` | — |
| Excel never overwrites feedback; authoritative store explained | `plan_writer.py`; SQLite authoritative | S13 |
| Untrusted content cannot change permissions | `safety.py`, validation | S08, S11 |
| ≥10 scenarios (8 compulsory + 2 project-specific) | S01–S13 | `scenario_results.md` |
| Memory ON vs OFF, 3 cases, expectations first | `eval/expectations.json`, `memory_ab.md` | A1–A3 |
| Pass rate, 5 sampled claims, duplicates, model calls/latency/cost | `metrics.json` | `evidence_correctness`, `duplicate_actions`, `representative_run_cycle2` |
| 1-page proposal; 4–6 page report; demo script; viva; disclosure | `docs/` | — |
| Config example without secrets; versions; setup | `.env.example`, `requirements.txt`, README | — |

## 5. Design decisions (and why)

1. **Single coordinator, not multi-agent.** Assignment: a strong single agent earns full marks; the workflow is linear with one judgement per exercise. Multiple agents would add handoff failure modes without value.
2. **LLM chooses among actions; Python decides what is allowed.** Safety and correctness do not depend on prompt obedience. The cost is that the model can only be suboptimal, never unsafe.
3. **SQLite, not a vector DB.** Exact structured facts (weights, dates, versions).
4. **Recommendation ≠ decision.** Plans and `approvals` are separate tables; staleness is checked (an old revision cannot be approved).
5. **Conservative fallback order** `ask, repeat, deload, swap, progress`: when the model is invalid or down, do the least risky allowed thing.
6. **Pain never goes through the model.** Withhold the lift, advise rest and a professional, only the user can release.
7. **Offline stand-in provider** so everything is testable and reproducible without a key; clearly labelled in every output. It is not a claim about LLM quality.
8. **Fault injection built into the CLI** (`--faults`) so tool-failure scenarios run through the real program instead of mocks.
9. **Expectations written before the first run** and hashed, to keep the memory ON/OFF comparison honest.
10. **Name/ID in one file** (`docs/student.json`) because the proposal table's name did not match the account owner's other records; confirm it is right.

Policy constants (`config.py`): deload 0.90 of reference weight (rounded to the increment, strictly lighter); swap start 0.90 × load-ratio-estimated equivalent; evidence window 3 sessions; layoff ≥14 days or ≥2 missed sessions; implausible weight = >30 % off plan → ask; rating ≤2 with a failed lift is contradictory → ask; log caps 256 KB / 2000 rows / 200-char notes; checkpoint ≤8 KB.

## 6. Build log (what was done, in order)

1. Read assignment + student's proposal table; chose scope = student's workflow exactly (onboard once → cycle log → compute → LLM action → show evidence → approve → save; pain rule; minimum demo; Groq + Pydantic).
2. Schema, util, config, DB wrapper (SAVEPOINT transactions, WAL).
3. Action log, fault injector, tool registry with retry.
4. Safety screens (pain, injection).
5. Tools: log reader (caps, restkey fix for rows with extra cells), calculator (allowed-action envelope), memory store, plan writer.
6. LLM layer: schemas, Groq client (stdlib), offline stand-in, scripted double, validation, repair, fallback.
7. Coordinator phases, approvals, corrections, holds, questions, resume, erase; renderer; CLI.
8. Sample data generator (csv module; early hand-rolled quoting had been broken) and 89 tests.
9. **Wrote `eval/expectations.json` before running the harness**; then harness + `run_all.py`.
10. First full run: 11/13. Both failures were *harness/message* issues, not agent defects: S01 checked equipment status after S04 had superseded v1 (now captured at the right moment); S06 expected the word "questions" in a refusal that said "AWAITING_ANSWERS" (the CLI message now also says to answer open questions). Re-run: 13/13.
11. Demo script (`run_demo.py`, includes a real `--no-memory` run on a snapshot), docs, proposal, report.

Bugs found and fixed during the build (all have tests): plan hash ignored profile/equipment version (stale plan could dedupe); CSV row with extra cells crashed the reader; evidence for missed sessions ignored missed dates inside the evidence window; a leftover dead expression in the catalogue validator.

## 7. Known limitations (be honest about these in the report/viva)

- Live Groq never exercised; stand-in numbers only. Mixed results with a real model are expected.
- Isolation is application-level (user-scoped queries), not DB permissions; CLI takes `--user` on trust (no authentication).
- `action_log` is append-only by convention, not by triggers; `erase` deletes a user's log rows.
- CSV-only input; no email/app/wearable integration. The assignment's "real read integration" is satisfied by local file evidence plus real SQLite writes and real Markdown/Excel files.
- Progression rules are generic heuristics; no periodisation, no RPE-based autoregulation beyond the 1–5 rating.
- Excel edits outside "My Notes"/"My notes" column are overwritten by design (generated views).

## 8. How to resume specific things

| Need | Do |
|---|---|
| Run everything | `pytest -q`; `python scripts/run_demo.py`; `python -m liftpilot.evaluation.run_all` |
| Interrupted cycle / failed export | `python -m liftpilot resume --user NAME` (idempotent) |
| See what the agent remembers | `status`, `history`, `inspect --table outcomes`, `log -n 50` |
| Reset a demo | delete the `.db` file or `erase --user NAME --confirm` |
| Change thresholds | `liftpilot/config.py` (then pytest; some tests assert exact weights) |
| Change name/ID in documents | `docs/student.json`, rerun both `docs/build_*.py` |
| Rebuild the ZIP | from the project's parent folder: `zip -r liftpilot_submission.zip liftpilot_submission -x '*/__pycache__/*' '*/.pytest_cache/*' '*/.env'` |

## 9. File map

See README "Repository map". Tests: `tests/test_calculator.py` (maths and envelope), `test_tools_and_safety.py` (readers, screens), `test_memory_and_llm.py` (store, Groq client with mock transport, validation, fallback), `test_plan_writer.py`, `test_agent_flow.py` (end-to-end flows).
