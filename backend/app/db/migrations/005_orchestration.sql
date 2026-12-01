-- 005: projects, shared memory, agent messages, scheduled/deadlined tasks.
--
-- A project is the boundary for shared memory and for agent messages: nothing
-- in project A is visible to project B, and a message may not cross projects.
-- Tasks gain a project, an earliest start time (scheduled_for) and a deadline.

CREATE TABLE IF NOT EXISTS projects (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    objective   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'completed', 'cancelled')),
    created_by  TEXT NOT NULL DEFAULT 'founder',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Shared project memory. One row is one durable fact, decision, requirement,
-- deliverable reference, dependency or outcome. Bounded on read, never on write.
CREATE TABLE IF NOT EXISTS project_memory (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id     TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL
                   CHECK (kind IN ('requirement', 'fact', 'decision', 'deliverable',
                                   'dependency', 'issue', 'outcome')),
    content        TEXT NOT NULL,
    importance     INTEGER NOT NULL DEFAULT 1,
    source_task_id TEXT,
    created_by     TEXT NOT NULL DEFAULT 'founder',
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_project_memory_project
    ON project_memory(project_id, kind, id DESC);

-- Structured agent-to-agent messages. Hop count is the delegation depth from
-- the first message, and the chain is bounded by config.
CREATE TABLE IF NOT EXISTS agent_messages (
    id             TEXT PRIMARY KEY,
    project_id     TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id        TEXT,
    sender         TEXT NOT NULL,
    recipient      TEXT NOT NULL,
    purpose        TEXT NOT NULL,
    required_action TEXT NOT NULL,
    expected_output TEXT NOT NULL,
    payload        TEXT NOT NULL DEFAULT '',
    parent_id      TEXT REFERENCES agent_messages(id),
    hop_count      INTEGER NOT NULL DEFAULT 0,
    token_estimate INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'sent'
                   CHECK (status IN ('sent', 'acknowledged', 'completed', 'rejected')),
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_project
    ON agent_messages(project_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_agent_messages_recipient
    ON agent_messages(recipient, status, id DESC);

ALTER TABLE tasks ADD COLUMN project_id TEXT REFERENCES projects(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN scheduled_for TEXT;
ALTER TABLE tasks ADD COLUMN deadline_at TEXT;
ALTER TABLE tasks ADD COLUMN review_round INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_tasks_ready
    ON tasks(status, scheduled_for, priority);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id, status);
