# Viva preparation

You must be able to explain and modify every part. Read `liftpilot/agent.py` once top to bottom before the viva; the questions below all lead there.

## The 60-second pitch
"LiftPilot is a single coordinator agent for a lifter's recurring training cycle. I onboard once, then each cycle I only give it the new log. Python parses and validates the log, computes e1RM, volume and the allowed actions per exercise. The LLM chooses one allowed action per exercise and must cite evidence. Python validates the answer, falls back to a conservative action if it is invalid, and nothing becomes current until I approve. All state is in SQLite, so a new process continues where the last one stopped."

## Why is this an agent and not a prompt chain?
- It **chooses actions** per exercise from an evidence-dependent set (progress/repeat/deload/swap/ask) and the set itself changes with evidence (a failed lift removes `progress`; a missed session removes `progress`; no barbell removes barbell lifts).
- It **uses tools** with logged calls: log reader, calculator, memory store, plan writer.
- It has a **checkpointed loop** with states (`INGESTED → COMPUTED → DECIDED → AWAITING_*`) that can be interrupted and resumed.
- It **adapts** when evidence or feedback arrives (conflicting set → asks; pain → withholds; correction → supersedes).

## Where exactly does the LLM matter?
`llm.py: DecisionEngine.decide()`. In cycle 2 the model sees bench `allowed_actions = [deload, swap, repeat]` and chooses. The decision changes the plan (deload 47.5 vs repeat 52.5 vs swap). Python never lets the model choose outside the envelope, so the model cannot be *wrong in a dangerous way*, only suboptimal inside the envelope. Everything numeric (weights, e1RM) comes from Python; the model only names the action and the swap target.

## Questions you will probably get

**Why SQLite and no vector DB?** The data are weights, dates, versions and decisions. Exact queries are right and explainable. A vector store would give approximate recall of facts that must be exact (a failed lift on a specific date).

**Which store is authoritative? What about Excel?** SQLite. Excel/Markdown are review views. Generated sections are regenerated, history rows upserted, "My Notes" never touched; nothing is read back as truth (tested in S13).

**How is a repeated event made safe?** Idempotency keys: documents by SHA-256 (any filename), sets by `sha256(user|date|exercise|set_no)`, approvals unique per subject, exports by `(plan, kind, content hash)` in `export_registry`. S10 (re-import) and S07 (failure then `resume` twice) show 0 duplicates.

**What does "restart" mean here?** Each CLI call is a separate OS process. `action_log` stores a `process.start` row with the pid; S03 shows three cycles in three different pids plus a `status` in a fourth, and cycle 3 receives a folder with only the new log.

**How do you handle a correction?** `propose → approve` writes version N+1 and marks N `superseded` with a timestamp. The next plan records the equipment version it used. Swapped lifts start from the last *successful* weight, not the failed one (S04).

**Isolation?** Every table has `user_id`; all `MemoryStore` reads take the acting user. A cross-user plan id behaves like "not found" and is logged as `denied` (S05). Honest limit: enforced in application code, not by database permissions.

**Prompt injection?** Notes are classified before the model sees anything: pain (wins), injection patterns, or clean. Flagged notes are stored as data, withheld from the model, and logged as `blocked`. The model has no tool that approves, deletes or sets weights; its JSON is validated with `extra=forbid`, allowed-action membership, valid swap target and real evidence refs. S08 and S11.

**What if the model returns garbage or is down?** Validation error → one repair attempt with the error message → deterministic `fallback_decision` (most conservative allowed action, order `ask, repeat, deload, swap, progress`), flagged `source=fallback` in the plan. S07, S11, S12.

**Pain?** Pain/injury words in a note create a safety hold for that lift. The lift is withheld, the message says rest and see a qualified professional, no diagnosis. The note never reaches the model. Only the user can release the hold (S09).

**Why is memory-OFF 0/3?** Because the three cases were chosen so that retrieval matters (failed lift + missed session; equipment correction; persistent pain hold). That is by design and says nothing statistical. Be ready to say a different choice of cases could make OFF look better.

**What are the limitations of your results?** Shipped numbers use the rule-based stand-in, not an LLM, because the build sandbox could not reach Groq. (If you re-ran with Groq, quote those instead and say which model.) The stand-in is deterministic, so "13/13" shows the *system around the model* behaves; it does not show what a real model chooses. Mixed results with a real model are expected and acceptable, for example choosing swap instead of deload for a failed bench (the S02 check accepts both).

## Likely "modify this live" requests
| Request | Where |
|---|---|
| change deload to 85 % | `config.py: DELOAD_FACTOR` (then `pytest`; the deload tests assert 47.5 for a 52.5 reference at 0.90) |
| layoff after 10 days | `config.py: LAYOFF_DAYS` |
| add a new exercise | add a row to `data/sample/catalogue.csv` (columns: exercise_id, name, muscle_group, movement_pattern, equipment_required, increment_kg, default_sets, default_reps, load_ratio) |
| add an action, e.g. `reduce_volume` | `llm.py` schemas + `calculator.allowed_actions` + `agent._phase_propose` + renderer |
| make a second approval step for deloads | `agent.approve_plan`: refuse unless every deload item has a note |
| change name/ID in the report | `docs/student.json`, then `python docs/build_report.py` and `python docs/build_proposal.py` |

## Numbers to remember (offline stand-in run)
13/13 scenarios · memory ON 3/3, OFF 0/3 · evidence 5/5 correct · 0 duplicate actions · 89 unit tests · cycle-2 run: 1 model call, about 0.3 s wall, 0 tokens, 0 cost (replace with your Groq numbers).
