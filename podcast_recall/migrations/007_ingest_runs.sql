-- R1: the one background library build (sync, find podcasts, match, transcribe, index).
-- A run left in 'running' (the app was quit or crashed) is resumed the next time the app starts.

CREATE TABLE ingest_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    reason      TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL CHECK (state IN ('running', 'done', 'partial', 'failed', 'stopped')),
    stage       TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    finished_at TEXT,
    notes_json  TEXT NOT NULL DEFAULT '[]',
    error       TEXT
);
CREATE INDEX idx_ingest_runs_user ON ingest_runs (user_id, id);
