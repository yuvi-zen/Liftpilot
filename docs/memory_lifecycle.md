# Memory lifecycle

SQLite (`liftpilot.db`, schema in `liftpilot/schema.sql`) is the **authoritative** store. Markdown and Excel files are *review views* generated from it. Nothing is read back from them as truth.

## Four memory components

| Component | Where | Contents | Bounded how |
|---|---|---|---|
| **Working state** | `cycles.state_json` + `pending_questions` | current phase, ingest counts, signals, rejected actions, open questions | ≤ 8 KB (`MAX_STATE_BYTES`), checkpointed after every phase so an interrupted cycle resumes |
| **Long-term memory** | `profile_versions`, `equipment_versions`, `workout_plans`/`plan_items`, `approvals`, `exercise_outcomes`, `sessions` (incl. missed), `safety_holds` | approved baseline, approved plans, decisions, failed lifts, missed sessions, holds, corrections | never pruned automatically; versioned |
| **Source knowledge** | `source_documents`, `catalogue_exercises`, `set_logs`, `set_revisions` | the imported files (SHA-256, size, name, time), the exercise catalogue, raw sets and any revisions | one row per distinct content hash |
| **Audit / episodic trace** | `action_log`, `llm_calls`, `export_registry`, `erasure_log` | every tool call, memory read/write, model request/response, approval, error with timestamp | append-only by convention (the code only INSERTs; nothing UPDATEs or DELETEs these rows except the user-requested erase). This is not enforced by database triggers or permissions |

No vector database: the workflow is structured (weights, dates, versions), so exact queries are correct and explainable. Semantic retrieval would add cost and an unexplained failure mode without helping any scenario.

## What is saved, why, when it is read

| Saved | Why | Read when |
|---|---|---|
| Profile (goal, days/week, starting weights, program), equipment list — **versioned** | stable facts the user should not repeat | every cycle (`profile.current`, `equipment.current`); a partial unique index guarantees one approved row per user |
| Source documents (hash) | idempotent re-import; provenance | on every `cycle`: same hash → "already processed", no new rows |
| Sets, sessions, **missed** sessions | evidence for progression | last 3 sessions per exercise + all missed dates since the last performance |
| Exercise outcomes (success / partial / failed, e1RM, volume) | failed lifts must outlive the day they happened | `failed_lifts.all`; last-success weight for swaps and deloads |
| Plans + items with evidence refs + who decided (llm / deterministic / fallback) | explain and reproduce every recommendation | `plan.current` as the reference weight for the next cycle |
| Approvals (separate table: user, subject, decision, actor, note, time) | recommendation ≠ decision | stale-plan and permission checks |
| Safety holds | a pain report must persist beyond the log it appeared in | `holds.open` every cycle; only a user release clears it |
| Pending questions | conflicts are asked, never guessed | block approval until answered |
| Export registry | duplicate-free retries | before every export |

Retrieval is logged: each cycle writes `memory_read` rows (`profile.current`, `equipment.current`, `plan.current`, `holds.open`, `failed_lifts.all`, `missed_sessions.all`, …) so a reviewer can see exactly which memories shaped a decision. With `--no-memory` those reads are skipped and the cycle records `memory_enabled = 0`.

## Who may access it

Every row carries `user_id`; every query in `MemoryStore` takes the acting user and filters on it. A request for another user's plan raises `NotFound` (same as a missing id, so existence is not leaked) and writes a `denied` row to the action log. `ON DELETE CASCADE` ties all user data to `users`. Only an actor of type `user` (or `scripted_user` in tests) can create an approval; the model has no tool that writes one. Instructions in logs, notes or the model's own output cannot change permissions, recipients or the active policy (tested: S08, S11).

## Correction and history

- **Update**: `propose → approve` creates version N+1; version N becomes `superseded` with `superseded_at` equal to the new version's `approved_at`. Old versions are never edited or deleted.
- **Plans** are never overwritten; a changed proposal is a new revision, the old one is kept with its decision.
- **Edited re-exports of a log**: unchanged sets are skipped; changed sets create a `SET_CONFLICT` question, are never silently overwritten, and the resolution is recorded in `set_revisions`.
- **Implausible values** (e.g. 525 kg vs a planned 50 kg) are quarantined, asked about, and either confirmed or discarded by the user; the discarded value never enters history.
- **Spreadsheets**: the generated block of the Markdown file and the *Current Plan* sheet are regenerated; *Plan History* rows are upserted by plan id; *My Notes* and the "My notes" column are never touched. If the markers in the Markdown file are deleted, output goes to a sidecar `current_plan.generated.md` instead of overwriting.

## Deletion

`python -m liftpilot erase --user NAME` deletes every row of that user (cascade), writes an `erasure_log` entry holding only a truncated hash of the user id, the time and a row count (no content), and leaves other users untouched. The user's export folder is deleted too. The user's action-log rows are deleted as well, so the audit trail of an erased user does not survive.

## Retention and secrets

Local file, no retention limit by default; the user owns it. The Groq key lives only in `.env` / the environment and is never written to the database, logs, prompts or exports. Model requests contain exercise ids, weights, reps, ratings, allowed actions and evidence, plus the goal, days per week, equipment list and as-of date. They never contain free-text notes flagged as pain or instructions, the user id or the display name.
