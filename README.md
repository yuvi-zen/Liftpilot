# LiftPilot — a persistent gym-progression agent

Individual assignment, AI-4015 Agentic AI (persistent-memory agent).
Student details live in one file: `docs/student.json`.

**New here (human or agent)? Read `PLAN.md` first.** It says what is done, what is verified and what is left.

## What it does

A lifter onboards **once** (profile + exercise catalogue). Every training cycle they hand the agent **only the new session log** (sets, reps, weight, a 1–5 difficulty rating, missed sessions). The agent remembers everything else, works out the next workout, shows it with its evidence, and saves it **only after the user approves it**.

| Who | Does what |
|---|---|
| Deterministic Python | parse and validate files, compute volume / e1RM / progression step, build the set of **allowed actions** per exercise, enforce permissions, write to SQLite and exports |
| LLM (Groq) | picks **one allowed action** per exercise (`progress`, `repeat`, `deload`, `swap`, `ask`) and a swap target, with evidence references. Output is Pydantic-validated JSON. |
| The user | approves the baseline, every plan, equipment/profile corrections, answers questions, releases a pain hold |

Pain or injury notes are never a training problem: the lift is **withheld**, the user is told to rest and see a qualified professional, and the agent makes no medical judgement. Notes that look like instructions are stored as data and never shown to the model.

## Quick start

Requires Python 3.11+ (developed on 3.13).

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q                                      # 93 tests, ~10 s
python scripts/run_demo.py                               # full 16-step demo, offline stand-in model
python -m liftpilot.web --provider groq --port 8000      # web UI at http://127.0.0.1:8000
```

### Using the real model (Groq free tier)

```bash
cp .env.example .env          # then put your key in .env:  GROQ_API_KEY=...
python scripts/run_demo.py --provider groq
python -m liftpilot.evaluation.run_all --provider groq   # re-run the whole evaluation with the real model
python docs/build_report.py                              # rebuild the report with the new numbers
python docs/build_proposal.py                            # one-page proposal (reads docs/student.json)
# docs/make_figures.py redraws the architecture figure; it needs `pip install matplotlib` (the PNG is already included)
```

> **Honest note on the shipped results.** The sandbox this project was built in could not reach Groq, so the results in `eval/results/` were produced with the **offline rule-based stand-in** (`liftpilot/llm.py: OfflinePolicyProvider`). It is deterministic and clearly labelled in every output ("decisions by offline_policy"); it is *not* an LLM. The Groq client is tested with a mock transport (`tests/test_memory_and_llm.py`) but **has not been run against the live API**. Re-run the two commands above with your key before you submit and quote those numbers.

### Training splits & web UI

Plans are distributed across training days deterministically (`liftpilot/splits.py`) based on the lifter's chosen split (`auto`, `full_body`, `upper_lower`, `ppl`, `push_pull`, `arnold`, `bro_split`) and `days_per_week`. The web UI (`python -m liftpilot.web --provider groq --port 8000`) lets you choose or switch splits, auto-pick exercises from the 33-exercise catalogue, view plans grouped by training day, and prefill workout logs by day.

## Everyday use

```bash
python -m liftpilot onboard --profile data/sample/alex/profile.json --catalogue data/sample/catalogue.csv
python -m liftpilot approve --user alex --baseline
python -m liftpilot approve --user alex --plan 1                 # baseline workout
python -m liftpilot cycle   --user alex --log data/sample/alex/cycle1_log.csv
python -m liftpilot approve --user alex --plan 2
python -m liftpilot status  --user alex                          # state, next action, evidence, pending approvals
```

| Command | Purpose |
|---|---|
| `init-db`, `onboard` | create the database; read profile + catalogue once, propose baseline |
| `approve --baseline / --plan N / --equipment / --profile [--reject]` | the only way anything becomes current |
| `cycle --log FILE [--as-of DATE] [--no-memory] [--yes]` | submit a log, get the next proposal |
| `status`, `history`, `log`, `inspect --table T` | read state, versions, the audit trail, raw tables |
| `answer --question N --choice C`, `resume [--replan]` | answer a question; continue an interrupted cycle / retry a failed export |
| `change-equipment`, `change-profile` | propose a correction (needs approval; old value kept as *superseded*) |
| `release-hold --hold N --note ...` | user attests a professional cleared them |
| `export`, `erase` | re-export Markdown + Excel (manual notes preserved); delete all of a user's data |

Global flags: `--db FILE --out DIR --provider offline|groq --faults SPEC --json`. Exit codes: `0` ok, `2` refused (permission / state / validation), `3` tool failure (state saved; run `resume`).

Fault injection for the failure demos: `--faults plan_writer=2,llm=5` (or env `LIFTPILOT_FAULTS`).

## Repository map

```
PLAN.md                  handoff: status, requirement traceability, decisions, build log, next steps
liftpilot/               the agent
  agent.py               Coordinator: checkpointed phase loop, approvals, corrections
  llm.py                 schemas, Groq client, offline stand-in, scripted test double, validation, fallback
  memory.py  schema.sql  SQLite memory store (authoritative) and schema
  tools/                 log_reader.py  calculator.py  plan_writer.py   (+ memory store = 4th tool)
  safety.py              pain screen, instruction-injection screen
  actionlog.py           audit log, retries, fault injection
  splits.py              training splits (Full Body, Upper/Lower, PPL, Push/Pull, Arnold, Bro) and day assignment
  render.py  cli.py  web.py  readable CLI output, CLI, and local HTTP web server (`web/index.html`)
  evaluation/            harness.py (drives the real CLI) and run_all.py (13 scenarios + memory A/B + metrics)
data/sample/             fictional users (alex, sam, casey, dana, eve) and 33-exercise catalogue
eval/expectations.json   expected outcomes, written BEFORE the first run
eval/results/            scenario_results.md/.csv, memory_ab.md, metrics.json, transcripts/, pytest_output.txt, run_info.json
outputs/                 sample generated plans (Markdown + Excel), demo database, action log (JSONL)
docs/                    technical_report.docx/.pdf, proposal_one_page.docx, demo_script.md, memory_lifecycle.md, viva_prep.md, ai_disclosure.md
scripts/                 run_demo.py, make_sample_data.py
tests/                   93 tests
```

## Versions

Python 3.13.18 · pydantic 2.13.5 · openpyxl 3.1.5 · python-dotenv 1.2.3 · pytest 9.1.1 · python-docx 1.2.0 (report build only) · SQLite (stdlib) · Groq model `llama-3.3-70b-versatile` (override with `GROQ_MODEL`). The Groq client uses only the standard library (`urllib`).

## Limitations (see report section 8)

- Live Groq results are not included (see note above); the stand-in is rule-based and its "reasoning" is templated.
- Single local user per CLI session; no authentication. Isolation is enforced by user-scoped queries in the memory layer and tested, not by OS or database permissions.
- Log input is CSV only. No app or wearable integration, no email.
- The progression rules (e1RM by Epley, 90 % deload, +increment steps) are textbook heuristics, not individualised coaching. Not medical advice.
- Excel is a *review view*; edits to generated sheets are not read back as truth.
