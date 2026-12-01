# PROJECT_STATE — Nexus AI Office

**Owner:** Founder & Chairman (human). **CEO agent:** Atlas.
**Last updated:** 2026-12-01 (Phase 2 Step 1 + pytest temp-dir sandbox fix)
**DeepSeek docs read:** 2026-12-01 — <https://api-docs.deepseek.com>
Pages: Models & Pricing · Rate Limit & Isolation · Token & Token Usage · JSON Output · Tool Calls · Thinking Mode · Context Caching.

---

## Environment (verified, not assumed)

| Item | Value |
|---|---|
| OS | Windows 10 Pro 10.0.19045 (PowerShell 5.1) |
| Python | 3.13.7 · pip 25.2 · stdlib sqlite 3.50.4 |
| Node / npm | v24.22.0 / 11.19.1 (not used yet) |
| Docker | **not installed** → sandbox will be a jailed subprocess, not a container |
| Project path | `C:\Users\User\OneDrive\Desktop\Documents\Default Project` ⚠️ OneDrive-synced |
| Live database | `C:\Users\User\AppData\Local\NexusAI\nexus.db` (deliberately outside OneDrive) |

## Stack decisions

- **Backend:** Python 3.13 + FastAPI 0.165, pydantic 2.14, httpx 0.29 (async).
- **Database:** SQLite via stdlib `sqlite3`, WAL + `BEGIN IMMEDIATE`, versioned SQL migrations in `backend/app/db/migrations/`. No ORM — schema stays readable.
- **Money:** all budget logic in `backend/app/budget/ledger.py`; prices only in `config/models.yaml`; FX only in `config/budget.yaml`.
- **Secrets:** only `backend/.env` (gitignored), held as `SecretStr`, never logged; `redact_secrets()` scrubs error text.
- **Frontend:** React 18 + Vite 5 + TypeScript, built in Step 4. Served by FastAPI from `frontend/dist`; the browser talks only to our own backend, never to DeepSeek.

## Done

- **Step 1 — inspection:** tools/OS/network verified; repo state confirmed.
- **Step 2 — config:** `config/models.yaml` (Flash $0.30/$0.15 miss, $1.20/$0.60 output, Pro $1.32/$0.66, $3.96/$1.98 per 1M, peak/off-peak), `config/budget.yaml` (preferred 12 / hard cap 15 / reserve 3 / daily 0.40 BND, FX 1.291088 @ 2026-12-01), `config/schedule.yaml` (peak 01:00–04:00 & 06:00–10:00 UTC Mon–Fri = 09:00–12:00 & 14:00–18:00 Brunei), `backend/.env.example`.
- **Step 3 — engines:**
  - `app/llm/client.py`: async client, timeout, retries (429/5xx/timeouts only) with exponential backoff + jitter, circuit breaker, JSON schema output with one repair, bounded tool loop (echoes `reasoning_content` when `tools` present, as the API requires), SSE streaming, typed errors.
  - `app/budget/ledger.py`: atomic reserve → settle/release, daily/monthly totals, preferred/hard-cap/daily-target/Pro-cap rules.
  - `app/db/*`: connection pragmas + migration runner; `001_init.sql` (cost ledger, reservations).
  - `app/main.py`: `/health`, `/api/models`, `/api/budget/status`, `/api/budget/requests`; startup gate that refuses to start without a key.
- **Verification:** `30 passed` (pricing, tokens, budget rules, retries, breaker, JSON repair, tool loop, pre-flight budget refusal). Server booted on :8011, migrations applied, `/health` and `/api/budget/status` returned real JSON. Startup without a key exits with the clear message and no secret in output.
- **Step 4 — Atlas agent + chat UI:**
  - `agents/atlas/`: `charter.md` (authority, scope, working method, failure modes, escalation), `prompt.md` (operating prompt actually used), `config.yaml` (model policy mirror, empty `allowed_tools`, forbidden actions, approval gates), `output_schema.json` (plan schema: owner + dependencies + acceptance criteria), `checklist.md` (definition of done), `evals/` (routine-status, ambiguous-plan, approval-gate), `memory/` (preferences, decisions, lessons).
  - `app/llm/router.py`: **model/effort router**. routine → Flash, thinking **off**; standard → Flash + low effort; hard → Flash + high effort unless the task kind is on the Pro justification list; `max` effort only when `critical=True`. Pro additionally requires budget headroom and the monthly Pro cap. Every decision carries a written reason that is logged **and** stored in `cost_ledger.routing_reason`.
  - `app/agents/{profile,memory,atlas}.py`: agent spec loader, bounded private memory (short summary injected at the *start* of the prompt for prefix-cache hits), and the Atlas service with `chat()` + `stream()` (SSE event dicts).
  - `app/db/migrations/002_atlas.sql` + `app/db/conversations.py`: conversations and messages, with per-message model, routing reason, token split (incl. `reasoning_tokens`) and cost.
  - `/api/atlas/chat`, `/api/atlas/stream` (SSE), `/api/atlas/profile`, `/api/atlas/conversations`, `/api/atlas/conversations/{id}`.
  - `frontend/`: React + Vite + TS chat UI — streaming tokens, routing chip (model · thinking effort, reason on hover), per-message token and BND readout, live monthly budget bar. `npm run build` → `frontend/dist`, which FastAPI mounts at `/`.
  - `NEXUS_DISABLE_PAID_CALLS=1`: **paid-call kill switch**. Refuses before reserving budget or touching the network; surfaced in `/health` as `paid_calls_allowed`.
- **Verification:** `57 passed` (`pytest backend -q`, exit 0). `npm run build` → 32 modules, no TS errors. Live smoke test on :8014–:8020 with the kill switch on: `/health` reports `paid_calls_allowed: false`, chat returns `PaidCallsDisabled` 400, ledger rows unchanged. Browser check: UI renders, no console errors, bundle served as `text/javascript` (Windows' registry wants `text/plain`, which silently blanks the page — pinned in `main.py` and guarded by `test_static_ui.py`).
- **First live DeepSeek call (Flash):** one real routine conversation, thinking off, peak pricing, `status=ok`. 446 prompt + 92 completion tokens, 0 reasoning tokens, **BND 0.0003152837**. Atlas replied correctly and stayed inside its charter (declined to act, stated the Phase-1 gate). Recorded in `cost_ledger` and `messages`.
- **Step 5 — audit log and control plane:**
  - `003_audit_controls.sql`: `audit_log` (append-only) and `controls` (emergency stop + per-agent pause). Upgrading a *populated* database was tested on a copy of the live file: existing ledger/message rows preserved, new tables and triggers created.
  - `app/db/audit.py`: `AuditLog` with a SHA-256 hash chain (`prev_hash`, `row_hash`). SQLite triggers abort every `UPDATE` and `DELETE` on `audit_log`; `verify()` recomputes the chain and reports the first break.
  - `app/control.py`: `ControlPlane` — `engage/release_emergency_stop`, `pause/resume_agent`, `guard(agent)`, `status()`. State lives in the database so a stop survives a restart. Every change requires an actor **and** a reason, and writes an audit row.
  - Enforcement in `LLMService._reserve` and `check_can_pay`, i.e. *before* budget is reserved and before any HTTP request. Order: operator kill switch → emergency stop → agent pause → budget rules.
  - A refused turn now persists nothing: the pre-flight check runs before the conversation is created, and the refusal itself is audited (`outcome='refused'`).
  - API: `GET /api/system/status`, `POST /api/system/emergency-stop`, `POST /api/system/resume`, `POST /api/agents/{agent}/pause`, `POST /api/agents/{agent}/resume`, `GET /api/audit`, `GET /api/audit/verify`. The audit surface is **read-only** — the OpenAPI schema exposes only `GET` for both audit paths.
  - UI: red **Emergency stop** button, stop banner with the recorded reason, amber pause banner with a resume action, inline reason form (min 3 characters, required), composer disabled while stopped or paused.
- **Verification:** `86 passed` (`pytest backend -q`, exit 0). Browser run against a throwaway database at :8021 with paid calls disabled: stop engaged → banner + composer disabled; released → restored; Atlas paused → refusal; refused chat audited; chain valid at every step; zero console errors.
- **Step 6 — live browser conversation under a BND 0.02 cap:**
  - **Backup first.** `scripts/backup_db.py` takes a snapshot with SQLite's online backup API, not `Copy-Item`: the live database runs in WAL mode, so a plain copy can capture a torn or stale state. Snapshot `C:\Users\User\AppData\Local\NexusAI\backups\nexus-20261201-180740.db` (60.0 KiB), `PRAGMA integrity_check = ok`, taken before the server started.
  - **Per-run hard cap.** `NEXUS_HARD_CAP_BND` (through `load_budget(hard_cap_bnd=...)`) tightens the cap for one run and is enforced by the same reservation path as the monthly budget. It can only lower the configured cap; anything higher raises `ConfigError`. `/api/budget/status` reports both `hard_cap_override_bnd` and `configured_hard_cap_bnd`.
  - **Three turns, one conversation, driven from the chat UI** — Flash, thinking off, off-peak:

| # | prompt in (cache hit/miss) | completion | reasoning | USD | BND | latency |
|---|---|---|---|---|---|---|
| 1 | 471 (256 / 215) | 224 | 0 | 0.00016742 | 0.000216154 | 2.06 s |
| 2 | 729 (512 / 217) | 106 | 0 | 0.00009769 | 0.0001261264 | 1.35 s |
| 3 | 871 (640 / 231) | 55 | 0 | 0.00006957 | 0.000089821 | 1.03 s |
| **total** | **2,071** | **385** | **0** | **0.00033468** | **0.0004321014** | |

  - **2.2% of the BND 0.02 cap**; no reservations left open. Ledger rows 2–4, all `status='ok'`. Recomputed by hand from the off-peak rates in `config/models.yaml` (0.003 / 0.15 / 0.60 USD per 1M); each row matches to the last stored digit.
  - Combined with the earlier Phase-1 call, the month stands at **BND 0.0007473851** (the status endpoint rounds to 0.000747).
  - **Audit:** 3 rows, action `atlas.stream`, outcome `ok`, each carrying model, `thinking=false`, `reasoning_effort=null`, the token split and the cost. Chain valid; head `ae87e69368bbfdc8d86ca07ca2790898f450723e3a6ac6c018db891fb319042e`.
  - **Bug the live test caught:** the SSE `routing` event was flat while the UI read `event.routing`, so no routing chip and no token/cost footer ever rendered. The event now carries the nested object as well; a regression assertion covers it. Cost also rounded to 4 dp (every turn read `0.0001`); it now shows 6 dp below one cent.
  - **Verified in-browser:** three replies rendered, chips and footers present on turns 2–3, zero console errors, and the conversation id survived a server restart (the fix was backend-only, so the page was never reloaded). Turn 1 has no footer on screen because it streamed before the fix; its data is in `messages` and `cost_ledger`.
  - **Not independently verified — the DeepSeek usage page.** The app records only the `usage` block the API returns, and I cannot read the account dashboard. The Founder should compare **USD 0.00033468** for these three turns; at this scale the dashboard may round to `$0.00`.
- **Step 7 — Phase 1 gate confirmed:**
  - Every master-prompt requirement was walked against code, tests and live records; the evidence is in the gate table below.
  - `a205223` pushed to `main` after a repeat secret scan: 71 blobs, zero credential shapes, no `.env`/database/key files. Remote and local both `a205223`.
  - Closed the one requirement that had no proof: `test_at_most_two_paid_requests_run_at_once` fires six mocked calls and asserts the peak in-flight count is exactly 2. Suite is now **93 passed**.
  - No Phase 2 work was started. Atlas remains the only agent.
- **Step 8 — Phase 2 Step 1: orchestration engine (queue + bounded dispatcher).**
  - **Config, not code:** `config/orchestrator.yaml` holds `max_concurrent_tasks: 2`, `default_max_attempts: 2`, `max_attempts_cap: 5`, `task_timeout_seconds: 180`, `max_tasks_per_run: 20`, `default_assignee: atlas`. Loaded and validated by `OrchestratorSettings` in `app/config.py`; nothing is hardcoded in the engine.
  - **Migration `004_tasks.sql`:** `tasks` (queued / running / completed / failed / cancelled, CHECK-constrained, priority, complexity, attempts, per-task cost and token totals, error, output) and `task_dependencies` (FK pair, no self-dependency). Applied additively to a **copy of the populated live database**: 4 ledger rows, 11 message rows and 3 audit rows preserved; only `004_tasks` applied; `PRAGMA integrity_check = ok` (`scripts/check_upgrade.py`).
  - **`app/orchestrator/tasks.py` — durable queue.** Create/get/list/counts; `claim()` takes the highest-priority task that is `queued` **and** whose dependencies are all `completed`, inside one `BEGIN IMMEDIATE` transaction; `complete()`, `fail()` (retry until `max_attempts`, then terminal, `terminal=True` for unfixable faults), `requeue()` (refund an attempt), `cancel()` (cascades to queued dependents), `cancel_dependents()` after a terminal failure.
  - **`app/orchestrator/engine.py` — bounded drain.** Pre-flight refuses before claiming anything when paid calls are disabled, the emergency stop is engaged, or no executor exists. Then it runs at most `max_concurrent_tasks` tasks, refills a slot as soon as one settles, stops at `max_tasks_per_run`, and uses `asyncio.wait_for` per task. One drain at a time per process (`OrchestratorBusy`). A paused agent is skipped for that run, its attempt refunded, and the other agents keep working. Budget/control refusals requeue instead of failing, so pressing stop cannot burn retry budget.
  - **`app/orchestrator/runner.py` + `registry.py`:** `AgentTaskRunner` turns one task into one `LLMService.complete()` call through the existing router (so model choice, cost reservation, control-plane enforcement and the ledger are the same Phase-1 paths). `AgentRegistry` discovers `agents/*` and builds executors only for agents with `enabled: true`; adding a specialist later is a directory, not a code change.
  - **API:** `POST /api/tasks`, `GET /api/tasks`, `GET /api/tasks/{id}`, `POST /api/tasks/{id}/cancel` (reason required), `POST /api/orchestrator/run`, `GET /api/orchestrator/status`. Creation validates the assignee against enabled agents, caps `max_attempts`, and is audited (`task.create`). Every engine transition is audited: `task.completed`, `task.retried`, `task.failed`, `task.refused`, `task.cancelled`, `orchestrator.refused`, `orchestrator.run`.
  - **Verification:** `122 passed` (`pytest backend`, exit 0) — 27 orchestration tests plus 2 test-environment guards; suite runs inside the file sandbox now, no elevated permissions. Smoke test on `:8031` with a throwaway database and `NEXUS_DISABLE_PAID_CALLS=1`: created a task and a dependent task (`ready=false` until the first completes), run refused without spending, chain valid, cancel cascaded. No live paid task was executed — see below.
  - **pytest temp-dir fix:** pytest's `0o700` temp dirs were unreadable under the sandbox. `--basetemp=.pytest_tmp` (project-local, gitignored) plus a scoped `Path.mkdir` mode relaxation in `backend/tests/conftest.py`; details in Exact run commands.

## In progress

- Nothing mid-change. Phase 2 Step 1 is complete and verified as far as mock + refusal paths go. Its paid path has **not** been run live yet.

## Next — Phase 2, in order

1. **Specialist agents** behind the same control plane and queue (e.g. analyst, builder, reviewer) — each is an `agents/<name>/` directory with `enabled: true`; the registry picks it up on restart.
2. **Live, tiny engine run:** one routine Flash task through `/api/orchestrator/run` under a tightened `NEXUS_HARD_CAP_BND` (needs the Founder's go-ahead; nothing was spent in Step 8).
3. **Jailed subprocess sandbox** for code execution: CPU / memory / wall-clock limits, no network (no Docker on this machine).
4. Then the task board UI (queue + per-task status/output) on top of the existing endpoints.
5. Optional hardening carried over: publish the audit head hash, populate 2026 Chinese holidays, restore conversation history in the UI.

## Known issues / risks

- **API key is present** in `backend/.env` (never printed, never committed). Live calls are therefore possible; use `NEXUS_DISABLE_PAID_CALLS=1` for any non-billing work.
- **Docker absent** → code execution (Phase 2+) must use a jailed subprocess with CPU/memory/time limits and no network. Stated plainly, not simulated.
- `config/schedule.yaml → cn_public_holidays` is empty: Chinese holidays for 2026 are not verified yet. Empty list only makes cost estimates slightly pessimistic (safe direction).
- Streaming: if the API returns no usage block, the ledger records `status='estimated_usage'` using the local estimator. That is marked, never presented as exact.
- Repo is **public**. `main` is two local commits ahead of `origin/main` (`7d29802`) with Phase 2 Step 1, not pushed. `backend/.env` and the SQLite database are gitignored; no secrets are tracked.
- **Four** live paid requests exist: the Phase-1 turn plus the three Step 6 turns, **BND 0.0007473851** in total. No other paid traffic.
- **The 2-request ceiling is per process.** Single-process Phase 1 is covered; a multi-worker deployment would need a shared limiter before it is safe.
- **The UI does not restore history on reload.** Conversations persist in SQLite; the screen does not reload them. Cosmetic, but it is a real limitation.
- **Audit chain limit, stated plainly:** `verify()` catches deletions and naive edits. Someone who drops the triggers *and* recomputes every hash leaves a self-consistent chain, and Phase 1 has no external anchor to catch that. A published head hash or an off-box copy would close it.
- **Pre-existing rows in the live database:** four old user rows (ids 1, 3, 4, 5) predate the pre-flight fix. Only ids 3–5 are orphans — id 1 has an assistant reply. An earlier note called all four orphans; that was wrong by one. All four were left untouched, because rewriting history is what the audit log exists to prevent.
- **Emergency stop is fail-safe but not fail-open-proof:** it is stored in the database, so it survives restarts. Clearing it requires a stated reason from an operator, which is audited.
- **The orchestration engine's paid path is not live-tested.** Mocked executors and every refusal path are covered; a real Flash task through `/api/orchestrator/run` has not run yet. Nothing was spent in Step 8.
- **`POST /api/orchestrator/run` is synchronous.** A drain of many tasks (each up to 180 s) holds one HTTP request open. Fine for a handful of tasks; a job runner is the next step if queues get long.
- **Task executors are built at startup.** A newly added `agents/<name>/` directory needs a server restart; that is deliberate (no config re-read on the hot path).
- **The drain lock is per process,** like the 2-request ceiling. One uvicorn worker is assumed; multi-worker needs a shared queue lock.
- **Task cost can understate a failed attempt.** A paid call that fails after being charged (e.g. structured-output validation) lands in `cost_ledger` but not on the task row. The ledger remains the money truth; the task field is informational.
- **Engine runs only when asked.** There is no background scheduler: a task stays `queued` until `/api/orchestrator/run` is called. That is intentional while budget discipline is the priority.

## Exact run commands

```powershell
# from the project root
.\.venv\Scripts\python.exe -m pytest backend -q

# consistent live-database backup (run before any live/spending session)
.\.venv\Scripts\python.exe scripts\backup_db.py

# frontend (only when UI source changes)
cd frontend
npm install
npm run build        # -> frontend/dist, served by FastAPI at /

# run the API (needs backend\.env with DEEPSEEK_API_KEY)
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
# then: http://127.0.0.1:8000/        (chat UI)
#       http://127.0.0.1:8000/health
#       http://127.0.0.1:8000/api/budget/status

# safe mode: start with spending disabled (UI / demos / smoke tests)
$env:NEXUS_DISABLE_PAID_CALLS="1"

# tighten the hard cap for one run (can only lower the configured cap)
$env:NEXUS_HARD_CAP_BND="0.02"

# emergency stop (durable across restarts; needs a reason)
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/system/emergency-stop `
  -ContentType application/json -Body '{"reason":"runaway spending"}'
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/system/resume `
  -ContentType application/json -Body '{"reason":"fixed and reviewed"}'

# audit trail
Invoke-RestMethod http://127.0.0.1:8000/api/audit?limit=20
Invoke-RestMethod http://127.0.0.1:8000/api/audit/verify

# ---- Phase 2: task queue / orchestration engine ----
# create a task (assignee defaults to orchestrator.yaml default_assignee)
$t = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/tasks `
  -ContentType application/json -Body '{"subject":"Draft the Q4 summary","priority":"high"}'
# create a task that only becomes ready after $t completes
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/tasks `
  -ContentType application/json `
  -Body ('{"subject":"Review the draft","dependencies":["' + $t.id + '"]}')
# inspect the queue
Invoke-RestMethod http://127.0.0.1:8000/api/tasks
Invoke-RestMethod http://127.0.0.1:8000/api/orchestrator/status
# dispatch ready work (paid; refuses cleanly if stopped / disabled / over budget)
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/orchestrator/run `
  -ContentType application/json -Body '{}'
# cancel a task and its queued dependents
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/tasks/$($t.id)/cancel" `
  -ContentType application/json -Body '{"reason":"no longer needed"}'

# migration check for a populated database (copies, then applies pending only)
.\.venv\Scripts\python.exe scripts\check_upgrade.py `
  "$env:LOCALAPPDATA\NexusAI\nexus.db" "$env:TEMP\nexus-upgrade-copy.db"
```

> **pytest temp directories work inside a restricted sandbox.** pytest creates
> its basetemp and every per-test dir with `mode=0o700`; a Windows file sandbox
> that emulates POSIX modes turns that into an ACL the creating process cannot
> read, so collection failed before any test ran. Two small changes fix it
> without extra permissions:
>
> 1. `backend/pyproject.toml` sets `--basetemp=.pytest_tmp`, keeping the temp
>    tree next to the project instead of in the OS temp dir;
> 2. `backend/tests/conftest.py` relaxes exactly that one mode (`0o700` →
>    `0o755`) on `Path.mkdir` for the test run. App code never uses `0o700`,
>    so application behaviour is unchanged.
>
> `.pytest_tmp/` is gitignored. `test_test_environment.py` guards both the
> shim and the project-local basetemp. Verified with `122 passed`; run from the
> project root as `<.venv>\Scripts\python.exe -m pytest backend`.

## Cost spent so far

**BND 0.0007473851** across four live DeepSeek Flash requests:

- Phase 1: 446 in / 92 out, peak rate — **BND 0.0003152837**.
- Step 6: 2,071 in / 385 out over three turns, off-peak — **BND 0.0004321014**.

Reasoning tokens: 0 in all four requests, so nothing to double-bill. Every other test mocks the HTTP layer; documentation pages were fetched free. **Step 8 added no paid calls:** the orchestration engine was verified with mocked executors, a refusal-only smoke test, and a throwaway database.

## Phase 1 gate status

| Requirement (master prompt) | Status | Evidence |
|---|---|---|
| Model IDs, prices and schedule live only in config; docs date recorded | ✅ | `config/models.yaml` (retrieved 2026-12-01), `budget.yaml`, `schedule.yaml`; typed loaders in `app/config.py`; no IDs/prices in logic |
| Official DeepSeek service: async, timeout, retries, breaker, streaming, typed errors | ✅ | `app/llm/client.py`; `test_llm_client.py`; live SSE run |
| Cost tracker counts reasoning tokens once, no double-billing | ✅ | separate `reasoning_tokens` column; `test_tokens.py`, `test_pricing.py`; 4 live rows, 0 reasoning |
| Budget 12 / 15 / 3 / 0.40 BND with atomic worst-case reserve before every paid call | ✅ | `app/budget/ledger.py` (WAL + `BEGIN IMMEDIATE`); `test_budget.py`; zero open reservations |
| At most 2 concurrent paid requests | ✅ | `asyncio.Semaphore(2)` at `client.py:122`; six-call test asserts a peak of exactly 2 |
| Router: routine → Flash, thinking off; Pro/high/max only with a logged reason | ✅ | `app/llm/router.py`; reason stored in `cost_ledger.routing_reason`; `test_router.py` |
| Atlas only, chartered, no other agent enabled | ✅ | `agents/atlas/` (charter, prompt, config, schema, evals, memory); no other agent wired |
| Chat UI streams; the browser never holds the key | ✅ | `frontend/src` → `/api/atlas/stream`; 3 UI-driven turns; zero console errors |
| Append-only audit log | ✅ | `003_audit_controls.sql` triggers; SHA-256 chain in `app/db/audit.py`; `test_audit.py`; 3 live rows, chain valid |
| Global emergency stop + per-agent pause, enforced before any spend | ✅ | `app/control.py`; guard in `check_can_pay`/`_reserve`; `test_controls.py`; browser check |
| One real tiny live Flash conversation | ✅ | Step 6: 3 turns, 2,071 in / 385 out, USD 0.00033468, 2.2% of the BND 0.02 cap |
| Secrets never printed, logged, committed or requested in chat | ✅ | scans (71 blobs, zero credential shapes); `.env` gitignored; `git ls-files` clean; key never leaves the server |
| Repo stays public with no privacy change | ✅ | public `AgenticAI_office_DataAnalytic_WebDevelopment`; `origin/main` = `7d29802`, local `main` ahead with Phase 2 Step 1 (unpushed) |
| Tests use mocked HTTP; live calls only when sanctioned | ✅ | 93 tests, all `MockTransport`; live runs were explicitly approved |
| PROJECT_STATE.md kept current | ✅ | this file, updated at every step |

## Phase 2 progress

| Step | Status | Evidence |
|---|---|---|
| 1. Durable task queue with dependency gating | ✅ | `004_tasks.sql`, `app/orchestrator/tasks.py`; claim is one `BEGIN IMMEDIATE`; tests cover gating, priority, retries, cascade cancel |
| 2. Bounded orchestration engine | ✅ | `app/orchestrator/engine.py`; concurrency ceiling, per-task timeout, `max_tasks_per_run`, one drain at a time, audited transitions |
| 3. Agent registry + task executor | ✅ | `app/orchestrator/registry.py`, `runner.py`; only `enabled: true` agents get work; Atlas is the only executor |
| 4. HTTP control surface | ✅ | `/api/tasks` (+ cancel), `/api/orchestrator/run`, `/api/orchestrator/status`; assignee/attempt validation |
| 5. Live paid task through the engine | ⏳ | not run — needs the Founder's go-ahead; no Phase 2 spend yet |
| 6. Task board UI | ⏳ | endpoints exist; no screen yet |
| 7. Jailed subprocess sandbox | ⏳ | next after specialist agents |

## Missing or deferred (not part of the Phase 1 gate)

- **Code-execution sandbox:** no Docker on this machine; Phase 1 needs none. Phase 2+ must use a jailed subprocess with CPU/memory/time limits and no network. Not built.
- **Audit external anchor:** `verify()` catches deletion and naive edits, but a full rewrite with recomputed hashes is self-consistent. Publishing the head hash or keeping an off-box copy would close it. Deferred.
- **2026 Chinese public holidays:** `config/schedule.yaml` list is empty, so peak pricing is assumed on those days. That over-estimates cost — safe direction.
- **UI history restore:** the database keeps every turn, but a page reload starts a fresh on-screen thread. Cosmetic; deferred.
- **Concurrency limiter is per process:** correct for the single-process Phase 1 server. A multi-worker deployment would need a shared limiter.
- **Pro route never exercised live:** only tests cover it. Deliberate — routine traffic never justified Pro, and Pro requires the monthly Pro cap.
- **Old rows left in place:** three orphan user messages (ids 3–5) plus the answered Phase-1 row (id 1) predate the pre-flight fix. Untouched on purpose.
