# PROJECT_STATE — Nexus AI Office

**Owner:** Founder & Chairman (human). **CEO agent:** Atlas.
**Last updated:** 2026-12-01 (Phase 1, after Step 5)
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

## In progress

- Nothing mid-change. Step 5 is complete.

## Next (Step 6–7)

1. Full test run, then one live conversation driven from the browser UI (needs an explicit go-ahead; each turn costs money).
2. Step 7: update this file, confirm the Phase-1 gate, report to the Founder.
3. Phase 2 candidates: specialist agents (behind the same control plane), task queue, jailed subprocess sandbox for code execution.

## Known issues / risks

- **API key is present** in `backend/.env` (never printed, never committed). Live calls are therefore possible; use `NEXUS_DISABLE_PAID_CALLS=1` for any non-billing work.
- **Docker absent** → code execution (Phase 2+) must use a jailed subprocess with CPU/memory/time limits and no network. Stated plainly, not simulated.
- `config/schedule.yaml → cn_public_holidays` is empty: Chinese holidays for 2026 are not verified yet. Empty list only makes cost estimates slightly pessimistic (safe direction).
- Streaming: if the API returns no usage block, the ledger records `status='estimated_usage'` using the local estimator. That is marked, never presented as exact.
- Repo is **public**. Phase 1 Steps 2–5 are committed and pushed to `main`. `backend/.env` and the SQLite database are gitignored; no secrets are tracked.
- One live paid request has been made (see "First live DeepSeek call"). No other paid traffic exists.
- **Audit chain limit, stated plainly:** `verify()` catches deletions and naive edits. Someone who drops the triggers *and* recomputes every hash leaves a self-consistent chain, and Phase 1 has no external anchor to catch that. A published head hash or an off-box copy would close it.
- **Pre-existing rows in the live database:** four user messages were persisted before the pre-flight fix, from turns that were then refused. They are left in place deliberately — the audit rule is that history is not rewritten.
- **Emergency stop is fail-safe but not fail-open-proof:** it is stored in the database, so it survives restarts. Clearing it requires a stated reason from an operator, which is audited.

## Exact run commands

```powershell
# from the project root
.\.venv\Scripts\python.exe -m pytest backend -q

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

# emergency stop (durable across restarts; needs a reason)
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/system/emergency-stop `
  -ContentType application/json -Body '{"reason":"runaway spending"}'
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/system/resume `
  -ContentType application/json -Body '{"reason":"fixed and reviewed"}'

# audit trail
Invoke-RestMethod http://127.0.0.1:8000/api/audit?limit=20
Invoke-RestMethod http://127.0.0.1:8000/api/audit/verify
```

## Cost spent so far

**BND 0.0003152837** — one paid DeepSeek Flash request (446 in / 92 out, thinking off, peak rate).
Every other test mocks the HTTP layer; documentation pages were fetched free. Step 5 added **BND 0.0000**.

## Phase 1 gate status

| Requirement | Status |
|---|---|
| Atlas chat works live | ✅ one live Flash conversation, thinking off, cost recorded |
| Costs recorded correctly | ✅ reasoning tokens counted, not double-billed; ledger row verified |
| Budget engine tests pass | ✅ |
| Other agents enabled | ⛔ correctly none |
| Audit log + emergency stop | ✅ append-only with hash chain; global stop and per-agent pause enforced pre-spend |
