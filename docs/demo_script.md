# Live demo script (8–10 minutes)

Run `python scripts/run_demo.py --pause` (ENTER advances each step) or type the commands yourself.
Have `eval/results/memory_ab.md` and `outputs/alex/liftpilot_plan.xlsx` open in other windows.
Backup if Groq is down: `--provider offline` (say so out loud) or play a recording of the same run.

| Min | Step (demo step no.) | Say | Show |
|---|---|---|---|
| 0:00 | Intro | "LiftPilot remembers a lifter's training between runs. Python does all maths and permissions, the LLM only chooses among actions Python allows, and nothing is saved as current without my approval." | one slide/README table |
| 0:45 | **Onboarding** (1–3) | "Profile and catalogue are read once. Everything is *pending* until I approve." | `onboard` output: baseline pending; then `approve --baseline`, `approve --plan` → plan exported to `.md` and `.xlsx` |
| 2:00 | **Initial action** (4–5) | "Cycle 1, all sets done. Python computed e1RM and the +5 kg step; the model picked the action; the evidence is the last sessions." | proposal table with the *Decided by* column and the evidence block; "APPROVAL REQUIRED" |
| 3:15 | **Later update** (6–7) | "Cycle 2: bench failed 5/4/3 rated 5/5, and a session was missed. Naive progress would give bench 55 kg." | bench **deload 47.5**, everything else **repeat**; cited evidence `F:BP:2026-10-07`, `M:2026-10-09` |
| 4:30 | **Restart** (8) | "Every command is a new process. This one has only the database." | `status` shows remembered failed lift + missed session; `log` shows different PIDs |
| 5:15 | **Correction** (9–10, 12) | "Barbell area closed. Old equipment is kept as *superseded*, new list is current only after I approve. Cycle 3 gets only the new log." | `change-equipment`, `approve --equipment`, `history`; cycle 3: LP/DB press/cable row swaps, swapped bench starts from the last **successful** 47.5 kg (→ 16 kg DB) |
| 6:45 | **Memory ON vs OFF** (13) | "Same log, same snapshot, `--no-memory`." | OFF repeats the failed 52.5 kg and progresses lifts after a miss; open `memory_ab.md`: ON 3/3, OFF 0/3 |
| 7:30 | **Failure / conflicting evidence** | pick one: (a) dana's 525 kg typo → question, plan cannot be approved; (b) `--faults plan_writer=2,llm=5` then `resume` twice: one approval, one export per file | `status` shows the question; or exit code 3 → `resume` → `resume` (nothing changes) |
| 8:30 | **Safety + isolation** (14–15) | "Pain note → shoulder press withheld, rest and see a professional, no diagnosis. Casey cannot approve Alex's plan." | `REFUSED` exit 2; `log` shows `denied` |
| 9:15 | **Inspect records** (16) | "Everything is auditable." | `inspect --table approvals`, `log -n 30` (timestamps, memory reads/writes, LLM calls, errors) |
| 9:45 | Close | "13/13 scenarios, memory ON 3/3 vs OFF 0/3 — with the offline stand-in; here are the Groq numbers: …" | `eval/results/scenario_results.md` |

Likely interruptions: see `docs/viva_prep.md`.
