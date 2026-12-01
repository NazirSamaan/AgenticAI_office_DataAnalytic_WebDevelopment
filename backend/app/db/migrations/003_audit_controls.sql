-- 003: append-only audit log + control plane (emergency stop, agent pause).
--
-- The audit log is append-only at the storage layer, not by convention:
-- triggers abort every UPDATE and DELETE. Each row also chains to the previous
-- one by hash, so even a writer that bypasses the triggers while dropping them
-- leaves a verifiable break in the chain.

CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    target    TEXT,
    outcome   TEXT NOT NULL,              -- ok | refused | error
    detail    TEXT,
    metadata  TEXT,                       -- JSON object as text
    prev_hash TEXT NOT NULL,
    row_hash  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target);

CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is refused');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is refused');
END;

-- Control plane: one row per agent plus one row per global switch.
CREATE TABLE IF NOT EXISTS controls (
    kind       TEXT NOT NULL,             -- 'global' | 'agent' | 'operator'
    name       TEXT NOT NULL,             -- 'emergency_stop' | agent name | 'paid_calls'
    enabled    INTEGER NOT NULL DEFAULT 0,
    reason     TEXT,
    changed_by TEXT,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (kind, name)
);

INSERT OR IGNORE INTO controls (kind, name, enabled, reason, changed_by, changed_at)
VALUES
    ('global', 'emergency_stop', 0, NULL, 'system', '2026-12-01T00:00:00+00:00'),
    ('agent', 'atlas', 0, NULL, 'system', '2026-12-01T00:00:00+00:00');
