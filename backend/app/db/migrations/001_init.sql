-- 001: cost ledger and budget reservations.
-- Costs are recorded per request; reservations make the "check then spend"
-- window atomic so two workers cannot both spend the last cent of budget.

CREATE TABLE IF NOT EXISTS cost_ledger (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT    NOT NULL,          -- ISO-8601 UTC
    month             TEXT    NOT NULL,          -- YYYY-MM, Brunei local month
    day               TEXT    NOT NULL,          -- YYYY-MM-DD, Brunei local day
    agent             TEXT    NOT NULL,
    task_id           TEXT,
    model             TEXT    NOT NULL,
    peak              INTEGER NOT NULL,          -- 1 = peak pricing applied
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL    NOT NULL,
    cost_bnd          REAL    NOT NULL,
    latency_ms        INTEGER NOT NULL DEFAULT 0,
    status            TEXT    NOT NULL            -- ok | estimated_usage
);

CREATE INDEX IF NOT EXISTS idx_cost_ledger_month ON cost_ledger(month, day);
CREATE INDEX IF NOT EXISTS idx_cost_ledger_agent ON cost_ledger(agent, created_at);

CREATE TABLE IF NOT EXISTS reservations (
    id            TEXT PRIMARY KEY,               -- uuid4
    created_at    TEXT NOT NULL,
    month         TEXT NOT NULL,
    day           TEXT NOT NULL,
    agent         TEXT NOT NULL,
    task_id       TEXT,
    model         TEXT NOT NULL,
    estimated_usd REAL NOT NULL,
    estimated_bnd REAL NOT NULL,
    status        TEXT NOT NULL,                  -- active | settled | released
    settled_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_reservations_status ON reservations(status);
CREATE INDEX IF NOT EXISTS idx_reservations_month ON reservations(month, status);
