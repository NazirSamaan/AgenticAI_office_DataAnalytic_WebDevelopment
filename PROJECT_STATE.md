# PROJECT_STATE — Nexus AI Office

**Owner:** Founder & Chairman (human). **CEO agent:** Atlas.
**Last updated:** 2026-12-01 (Phase 1, after Step 3)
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
- **Frontend:** not built yet (Step 4). Plan: React + Vite + TypeScript, speaking only to this backend.

## Done

- **Step 1 — inspection:** tools/OS/network verified; repo state confirmed.
- **Step 2 — config:** `config/models.yaml` (Flash $0.30/$0.15 miss, $1.20/$0.60 output, Pro $1.32/$0.66, $3.96/$1.98 per 1M, peak/off-peak), `config/budget.yaml` (preferred 12 / hard cap 15 / reserve 3 / daily 0.40 BND, FX 1.291088 @ 2026-12-01), `config/schedule.yaml` (peak 01:00–04:00 & 06:00–10:00 UTC Mon–Fri = 09:00–12:00 & 14:00–18:00 Brunei), `backend/.env.example`.
- **Step 3 — engines:**
  - `app/llm/client.py`: async client, timeout, retries (429/5xx/timeouts only) with exponential backoff + jitter, circuit breaker, JSON schema output with one repair, bounded tool loop (echoes `reasoning_content` when `tools` present, as the API requires), SSE streaming, typed errors.
  - `app/budget/ledger.py`: atomic reserve → settle/release, daily/monthly totals, preferred/hard-cap/daily-target/Pro-cap rules.
  - `app/db/*`: connection pragmas + migration runner; `001_init.sql` (cost ledger, reservations).
  - `app/main.py`: `/health`, `/api/models`, `/api/budget/status`, `/api/budget/requests`; startup gate that refuses to start without a key.
- **Verification:** `30 passed` (pricing, tokens, budget rules, retries, breaker, JSON repair, tool loop, pre-flight budget refusal). Server booted on :8011, migrations applied, `/health` and `/api/budget/status` returned real JSON. Startup without a key exits with the clear message and no secret in output.

## In progress

- Nothing mid-change. Step 3 is complete and committed locally.

## Next (Step 4)

1. `agents/atlas/` — `charter.md`, `config.yaml`, `output_schema.json`, `checklist.md`, `evals/` (3 cases), `memory/`.
2. `/api/atlas/chat` (non-streaming) and `/api/atlas/stream` (SSE) with conversation persistence.
3. Minimal chat UI (React + Vite + TS) with streaming, token/cost readout, budget banner.
4. Step 5: append-only audit log, global emergency stop, per-agent pause.
5. Step 6: full test run, then **one** live Flash conversation (needs the key).

## Known issues / risks

- **No API key yet** → the live Atlas test (Step 6) cannot run. Everything else does.
- **Docker absent** → code execution (Phase 2+) must use a jailed subprocess with CPU/memory/time limits and no network. Stated plainly, not simulated.
- `config/schedule.yaml → cn_public_holidays` is empty: Chinese holidays for 2026 are not verified yet. Empty list only makes cost estimates slightly pessimistic (safe direction).
- Streaming: if the API returns no usage block, the ledger records `status='estimated_usage'` using the local estimator. That is marked, never presented as exact.
- Repo is **public**. Phase 1 is committed locally and (after the Founder's go-ahead) pushed to `main`. `backend/.env` and the SQLite database are gitignored; no secrets are tracked.

## Exact run commands

```powershell
# from the project root
.\.venv\Scripts\python.exe -m pytest backend -q

# run the API (needs backend\.env with DEEPSEEK_API_KEY)
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
# then: http://127.0.0.1:8000/health
```

## Cost spent so far

**BND 0.0000** — zero paid DeepSeek requests. All tests mock the HTTP layer; the docs pages were fetched free.

## Phase 1 gate status

| Requirement | Status |
|---|---|
| Atlas chat works live | ⛔ blocked on API key (Step 4 not built yet either) |
| Costs recorded correctly | ✅ unit-tested, no live data yet |
| Budget engine tests pass | ✅ |
| Other agents enabled | ⛔ correctly none |
