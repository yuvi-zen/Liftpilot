-- LiftPilot memory schema (SQLite is the AUTHORITATIVE store).
-- Every table that holds user data carries user_id and is deleted with the user (ON DELETE CASCADE).
-- Recommendations (workout_plans/plan_items) and the user's decisions (approvals) are separate tables.
-- Versioned facts (profile_versions, equipment_versions) keep superseded rows with timestamps.

CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  user_id      TEXT PRIMARY KEY CHECK (length(user_id) BETWEEN 2 AND 32),
  display_name TEXT NOT NULL,
  created_at   TEXT NOT NULL
);

-- Source knowledge: every imported file, identified by content hash (idempotency key).
CREATE TABLE IF NOT EXISTS source_documents (
  doc_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id         TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  kind            TEXT NOT NULL CHECK (kind IN ('profile','catalogue','log')),
  filename        TEXT NOT NULL,
  sha256          TEXT NOT NULL,
  byte_size       INTEGER NOT NULL,
  row_count       INTEGER NOT NULL DEFAULT 0,
  rejected_rows   INTEGER NOT NULL DEFAULT 0,
  injection_flags INTEGER NOT NULL DEFAULT 0,
  imported_at     TEXT NOT NULL,
  UNIQUE (user_id, kind, sha256)
);

-- Long-term memory (versioned): approved profile. One approved row per user at a time.
CREATE TABLE IF NOT EXISTS profile_versions (
  profile_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id               TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  version               INTEGER NOT NULL,
  goal                  TEXT NOT NULL,
  days_per_week         INTEGER NOT NULL CHECK (days_per_week BETWEEN 1 AND 7),
  split                 TEXT NOT NULL DEFAULT 'auto',
  units                 TEXT NOT NULL DEFAULT 'kg',
  program_json          TEXT NOT NULL,          -- ordered list of exercise ids in the routine
  starting_weights_json TEXT NOT NULL,          -- {exercise_id: kg}
  status                TEXT NOT NULL CHECK (status IN ('pending','approved','superseded','rejected')),
  source_doc_id         INTEGER REFERENCES source_documents(doc_id),
  change_reason         TEXT,
  created_at            TEXT NOT NULL,
  approved_at           TEXT,
  superseded_at         TEXT,
  supersedes_id         INTEGER REFERENCES profile_versions(profile_id),
  UNIQUE (user_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_profile_one_approved
  ON profile_versions(user_id) WHERE status = 'approved';

-- Long-term memory (versioned): available equipment.
CREATE TABLE IF NOT EXISTS equipment_versions (
  equipment_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id       TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  version       INTEGER NOT NULL,
  items_json    TEXT NOT NULL,                  -- sorted list of equipment tokens
  status        TEXT NOT NULL CHECK (status IN ('pending','approved','superseded','rejected')),
  source_doc_id INTEGER REFERENCES source_documents(doc_id),
  change_reason TEXT,
  created_at    TEXT NOT NULL,
  approved_at   TEXT,
  superseded_at TEXT,
  supersedes_id INTEGER REFERENCES equipment_versions(equipment_id),
  UNIQUE (user_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_equipment_one_approved
  ON equipment_versions(user_id) WHERE status = 'approved';

-- Source knowledge: exercise catalogue (versioned by source document; only active rows are retrieved).
CREATE TABLE IF NOT EXISTS catalogue_exercises (
  user_id            TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  exercise_id        TEXT NOT NULL,
  source_doc_id      INTEGER NOT NULL REFERENCES source_documents(doc_id),
  name               TEXT NOT NULL,
  muscle_group       TEXT NOT NULL,
  movement_pattern   TEXT NOT NULL,
  equipment_required TEXT NOT NULL,             -- comma separated tokens, all required
  increment_kg       REAL NOT NULL CHECK (increment_kg > 0),
  default_sets       INTEGER NOT NULL,
  default_reps       INTEGER NOT NULL,
  load_ratio         REAL NOT NULL CHECK (load_ratio > 0),
  active             INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (user_id, exercise_id, source_doc_id)
);

-- Working state: one row per review cycle, with a bounded JSON checkpoint for resume after interruption.
CREATE TABLE IF NOT EXISTS cycles (
  cycle_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id        TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  cycle_no       INTEGER NOT NULL,              -- 0 = onboarding baseline plan
  as_of          TEXT NOT NULL,                 -- training-calendar date (manually advanceable)
  source_doc_id  INTEGER REFERENCES source_documents(doc_id),
  phase          TEXT NOT NULL,
  state_json     TEXT NOT NULL DEFAULT '{}',
  memory_enabled INTEGER NOT NULL DEFAULT 1,
  provider       TEXT,
  started_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  completed_at   TEXT,
  UNIQUE (user_id, cycle_no)
);

-- Recommendations made by the agent (never edited after creation).
CREATE TABLE IF NOT EXISTS workout_plans (
  plan_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id            TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  cycle_id           INTEGER NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
  revision           INTEGER NOT NULL,
  as_of              TEXT NOT NULL,
  profile_version_id INTEGER REFERENCES profile_versions(profile_id),
  equipment_id       INTEGER REFERENCES equipment_versions(equipment_id),
  provider           TEXT,
  blocked            INTEGER NOT NULL DEFAULT 0,   -- 1 = nothing safe to plan (safety hold on every exercise)
  plan_hash          TEXT NOT NULL,
  created_at         TEXT NOT NULL,
  UNIQUE (user_id, cycle_id, revision)
);

CREATE TABLE IF NOT EXISTS plan_items (
  item_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_id       INTEGER NOT NULL REFERENCES workout_plans(plan_id) ON DELETE CASCADE,
  user_id       TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  position      INTEGER NOT NULL,
  day_label     TEXT NOT NULL DEFAULT '',
  exercise_id   TEXT NOT NULL,
  exercise_name TEXT NOT NULL,
  action        TEXT NOT NULL CHECK (action IN ('baseline','progress','repeat','deload','swap','ask','withheld')),
  source        TEXT NOT NULL CHECK (source IN ('deterministic','llm','fallback')),
  sets          INTEGER,
  target_reps   INTEGER,
  weight_kg     REAL,                              -- NULL when withheld or waiting for an answer
  swapped_from  TEXT,
  rationale     TEXT NOT NULL,
  evidence_json TEXT NOT NULL,                     -- [{ref, text}]
  flags_json    TEXT NOT NULL DEFAULT '[]',
  UNIQUE (plan_id, exercise_id)
);

-- The user's decisions. One decision per subject (idempotent approvals).
CREATE TABLE IF NOT EXISTS approvals (
  approval_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  subject_type TEXT NOT NULL CHECK (subject_type IN ('baseline','plan','profile','equipment','hold_release')),
  subject_id   INTEGER NOT NULL,
  decision     TEXT NOT NULL CHECK (decision IN ('approved','rejected')),
  actor        TEXT NOT NULL,
  note         TEXT,
  decided_at   TEXT NOT NULL,
  UNIQUE (user_id, subject_type, subject_id)
);

-- Episodic memory: sessions that were done or missed.
CREATE TABLE IF NOT EXISTS sessions (
  session_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id        TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  session_date   TEXT NOT NULL,
  label          TEXT,
  status         TEXT NOT NULL CHECK (status IN ('done','missed')),
  reason         TEXT,
  source_doc_id  INTEGER REFERENCES source_documents(doc_id),
  imported_at    TEXT NOT NULL,
  UNIQUE (user_id, session_date, status)
);

CREATE TABLE IF NOT EXISTS set_logs (
  set_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id       TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  session_date  TEXT NOT NULL,
  exercise_id   TEXT NOT NULL,
  set_no        INTEGER NOT NULL,
  reps          INTEGER NOT NULL CHECK (reps >= 0),
  weight_kg     REAL NOT NULL CHECK (weight_kg >= 0),
  difficulty    INTEGER NOT NULL CHECK (difficulty BETWEEN 1 AND 5),
  note          TEXT,
  note_flag     TEXT NOT NULL DEFAULT '',          -- '', 'injection', 'pain'
  set_key       TEXT NOT NULL,                     -- sha256(user|date|exercise|set_no) = idempotency key
  source_doc_id INTEGER REFERENCES source_documents(doc_id),
  imported_at   TEXT NOT NULL,
  UNIQUE (user_id, set_key)
);

CREATE TABLE IF NOT EXISTS set_revisions (
  revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  set_id      INTEGER NOT NULL,
  old_json    TEXT NOT NULL,
  replaced_at TEXT NOT NULL
);

-- Derived per-exercise result of a session, computed in Python against the approved plan targets.
-- 'failed' rows are the "failed lifts" memory. 'quarantined' rows await a user answer.
CREATE TABLE IF NOT EXISTS exercise_outcomes (
  outcome_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id        TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  exercise_id    TEXT NOT NULL,
  session_date   TEXT NOT NULL,
  plan_id        INTEGER REFERENCES workout_plans(plan_id),
  planned_sets   INTEGER,
  target_reps    INTEGER,
  planned_weight REAL,
  top_weight     REAL NOT NULL,
  sets_completed INTEGER NOT NULL,
  reps_json      TEXT NOT NULL,
  failed_sets    INTEGER NOT NULL,
  avg_difficulty REAL NOT NULL,
  volume_kg      REAL NOT NULL,
  e1rm_kg        REAL NOT NULL,
  result         TEXT NOT NULL CHECK (result IN ('success','partial','failed','unknown','unplanned','not_performed')),
  status         TEXT NOT NULL DEFAULT 'valid' CHECK (status IN ('valid','quarantined','discarded')),
  source_doc_id  INTEGER REFERENCES source_documents(doc_id),
  computed_at    TEXT NOT NULL,
  UNIQUE (user_id, exercise_id, session_date)
);

CREATE TABLE IF NOT EXISTS pending_questions (
  question_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  cycle_id     INTEGER NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
  exercise_id  TEXT,
  code         TEXT NOT NULL,
  question     TEXT NOT NULL,
  options_json TEXT NOT NULL,
  detail_json  TEXT NOT NULL DEFAULT '{}',
  status       TEXT NOT NULL CHECK (status IN ('open','answered')) DEFAULT 'open',
  answer       TEXT,
  created_at   TEXT NOT NULL,
  answered_at  TEXT,
  UNIQUE (user_id, cycle_id, code, exercise_id)
);

-- Safety holds: pain / injury reports. The agent never judges them; only the user can release a hold.
CREATE TABLE IF NOT EXISTS safety_holds (
  hold_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id       TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  scope         TEXT NOT NULL,                     -- exercise_id or '*' for the whole session
  excerpt       TEXT NOT NULL,
  session_date  TEXT NOT NULL,
  source_doc_id INTEGER REFERENCES source_documents(doc_id),
  status        TEXT NOT NULL CHECK (status IN ('open','released')) DEFAULT 'open',
  created_at    TEXT NOT NULL,
  released_at   TEXT,
  release_note  TEXT,
  UNIQUE (user_id, scope, session_date)
);

CREATE TABLE IF NOT EXISTS llm_calls (
  call_id           INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id           TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  cycle_id          INTEGER,
  provider          TEXT NOT NULL,
  model             TEXT NOT NULL,
  attempt           INTEGER NOT NULL,
  status            TEXT NOT NULL,                 -- ok | invalid_json | schema_error | rejected | provider_error
  prompt_tokens     INTEGER,
  completion_tokens INTEGER,
  latency_ms        REAL,
  request_json      TEXT,                          -- exact payload sent (audit; used to prove untrusted text was withheld)
  response_text     TEXT,
  error             TEXT,
  ts                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS export_registry (
  export_id  INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  plan_id    INTEGER NOT NULL REFERENCES workout_plans(plan_id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,
  path       TEXT NOT NULL,
  content_sha TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (user_id, plan_id, kind, content_sha)
);

-- Append-only action log: tool calls, memory reads/writes, LLM calls, decisions, approvals, errors.
CREATE TABLE IF NOT EXISTS action_log (
  log_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ts              TEXT NOT NULL,
  user_id         TEXT,
  cycle_id        INTEGER,
  actor           TEXT NOT NULL,                   -- agent | user | system
  kind            TEXT NOT NULL,                   -- tool_call | memory_read | memory_write | llm_call | decision | approval | safety | error | state
  name            TEXT NOT NULL,
  status          TEXT NOT NULL,                   -- ok | error | skipped_duplicate | denied | blocked
  idempotency_key TEXT,
  latency_ms      REAL,
  detail_json     TEXT
);
CREATE INDEX IF NOT EXISTS ix_action_log_user ON action_log(user_id, log_id);

-- Erasure tombstones (no personal data kept, only a hash of the id and a time).
CREATE TABLE IF NOT EXISTS erasure_log (
  erasure_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  user_hash    TEXT NOT NULL,
  erased_at    TEXT NOT NULL,
  rows_deleted INTEGER NOT NULL
);

INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '1');
