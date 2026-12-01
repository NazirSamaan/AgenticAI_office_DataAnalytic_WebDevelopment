-- 004: durable task queue for the orchestration engine.
--
-- A task is the unit of delegated work. Its status is a small, explicit state
-- machine — queued -> running -> completed | failed, with queued -> cancelled
-- from the operator side — so no task can sit in an unnamed in-between state.
--
-- Dependencies are a separate table, and a task is only claimable when every
-- dependency is `completed`. That check lives in the claim transaction
-- (app/orchestrator/tasks.py), not in a prompt.

CREATE TABLE IF NOT EXISTS tasks (
    id                TEXT PRIMARY KEY,
    parent_id         TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    subject           TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    assignee          TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'queued'
                      CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    priority          TEXT NOT NULL DEFAULT 'normal'
                      CHECK (priority IN ('low', 'normal', 'high')),
    complexity        TEXT NOT NULL DEFAULT 'standard'
                      CHECK (complexity IN ('routine', 'standard', 'hard')),
    kind              TEXT NOT NULL DEFAULT 'work',
    critical          INTEGER NOT NULL DEFAULT 0,
    attempts          INTEGER NOT NULL DEFAULT 0,
    max_attempts      INTEGER NOT NULL DEFAULT 2,
    created_by        TEXT NOT NULL DEFAULT 'founder',
    output            TEXT,
    error             TEXT,
    cost_bnd          REAL NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens  INTEGER NOT NULL DEFAULT 0,
    model             TEXT,
    routing_reason    TEXT,
    started_at        TEXT,
    finished_at       TEXT
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id    TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, depends_on),
    CHECK (task_id <> depends_on)
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee, status);
CREATE INDEX IF NOT EXISTS idx_task_deps_depends_on ON task_dependencies(depends_on);
