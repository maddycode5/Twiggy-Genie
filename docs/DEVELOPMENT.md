# Development & Deployment Guide

## Prerequisites

- **Python** `3.13+`
- **Node.js** `20+` and `npm`
- **Docker Desktop** (PostgreSQL 16 + full-stack Compose)

## Running With Docker Compose

```powershell
Copy-Item .env.example .env
# Populate real local secrets in .env (never commit .env).
docker compose up --build -d
docker compose exec backend alembic -c backend/alembic.ini upgrade head
docker compose exec backend python -m app.db.seed
```

Inside Docker Compose, `backend` connects to `db:5432` via `DATABASE_URL` overridden in `docker-compose.yml`, bind-mounts `./backend`, `./mcp_server`, `./agent`, and `./data:ro`, and preserves PostgreSQL data in the named `pgdata` volume (never run `docker compose down -v` unless intentionally resetting).

After Python edits, reload the running backend container:

```powershell
docker compose restart backend
```

## Running Locally Without Docker

### Backend

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt -r backend/requirements-dev.txt
uvicorn app.main:app --app-dir backend --reload --host 0.0.0.0 --port 8000
```

Key endpoints:
- `GET /health` — fast liveness probe (HTTP 200 without DB dependency)
- `GET /health/ready` — readiness probe verifying PostgreSQL connectivity (`200` / `503`)
- `POST /mcp` — remote Streamable HTTP MCP server (Bearer auth required)
- `POST /api/eval/token` — fresh isolated eval user + bearer token (`{"token": "..."}`)
- `GET /docs` — FastAPI interactive OpenAPI docs

### Frontend

```powershell
npm --prefix frontend install
npm --prefix frontend run dev
```

## Verification Commands (Offline — Zero Live API Quota)

```powershell
# Python lint (note: evals/runner.py has a pre-existing user load_dotenv import block)
.\.venv\Scripts\ruff.exe check agent backend mcp_server tests evals/evaluators.py evals/reports_export.py

# Full unit, MCP contract, and integration test suite
.\.venv\Scripts\pytest.exe tests/unit tests/mcp_contract tests/integration -q

# Reproducible 16-check MCP smoke test over Streamable HTTP
.\.venv\Scripts\python.exe scripts/mcp_smoke_test.py --base-url http://127.0.0.1:8000
# Or self-contained against a temp seeded DB:
.\.venv\Scripts\python.exe scripts/mcp_smoke_test.py --spawn-local

# Offline 40-intent local-adapter evaluation & 40-scenario hidden regression suite
.\.venv\Scripts\python.exe -m evals.runner --mode local-adapter --output-prefix final_audit_local_40
.\.venv\Scripts\python.exe -m evals.hidden_regression --tag final_audit_predeploy

# Frontend typecheck & production build
npm --prefix frontend run typecheck
npm --prefix frontend run build

# Docker Compose syntax check
docker compose config --quiet
```

## Live & Mixed-Provider Evaluation (Manual — Consumes Quota)

Evaluation defaults to `EVAL_ALLOW_FALLBACK=false` (Gemini-only). Mixed-provider runs with Groq fallback must be explicitly requested and labelled separately. Checkpoints are saved incrementally as `*.checkpoint.jsonl` and resume automatically if interrupted by quota exhaustion (`ALL_PROVIDERS_UNAVAILABLE`).

```powershell
# Gemini-only (respects GEMINI_MAX_RPM=12, GEMINI_MIN_REQUEST_INTERVAL=5)
.\.venv\Scripts\python.exe -m evals.runner --mode live --output-prefix live_gemini_40

# Mixed-provider (Gemini primary + Groq fallback)
$env:EVAL_ALLOW_FALLBACK = "true"
.\.venv\Scripts\python.exe -m evals.runner --mode live --output-prefix live_mixed_40
```

## Rate-Limit & Fallback Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_PROVIDER` | `gemini` | Primary provider (`gemini` or `groq`) |
| `GEMINI_MAX_RPM` | `12` | Max outgoing Gemini requests per minute |
| `GEMINI_MAX_TPM` | `200000` | Target max Gemini input tokens per minute |
| `GEMINI_MIN_REQUEST_INTERVAL` | `5` | Minimum seconds between Gemini requests |
| `LLM_MAX_RETRIES` | `3` | Max transient retry attempts (413 compacts once; daily quota does not retry) |
| `LLM_FALLBACK_ENABLED` | `true` | Enable fallback provider for application requests |
| `LLM_FALLBACK_PROVIDER` | `groq` | Secondary provider name |
| `LLM_FALLBACK_COOLDOWN_SECONDS` | `90` | Transient cooldown duration (daily quota uses reset header or UTC midnight) |
| `EVAL_ALLOW_FALLBACK` | `false` | Keep `false` for Gemini-only benchmark runs |

## Production Deployment Checklist

1. **Secrets & keys:** Configure real `DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY` (if needed), `SUPABASE_JWT_SECRET`, `GEMINI_API_KEY`, and `GROQ_API_KEY` solely in host environment settings. Never store secrets in `.env.example` or `VITE_*`.
2. **CORS & MCP host security:** Set `CORS_ORIGINS` to your deployed frontend origin(s), `API_BASE_URL` and `MCP_SERVER_URL` to your deployed backend URL, and `MCP_ALLOWED_HOSTS` if enabling DNS-rebinding protection behind a custom domain.
3. **Database & migrations:** Point `DATABASE_URL` to persistent PostgreSQL (e.g. Supabase PostgreSQL), run `alembic -c backend/alembic.ini upgrade head`, and run `python -m app.db.seed` (idempotent; verifies 120 restaurants / 3,000 dishes / 6 cities / 9 closed).
4. **Frontend build-time vars:** Provide `VITE_API_BASE_URL`, `VITE_APP_NAME`, `VITE_SUPABASE_URL`, and `VITE_SUPABASE_ANON_KEY` at Vite build time. If deploying via the `frontend/Dockerfile` `prod` (`nginx:1.27-alpine`) stage rather than Vercel/Netlify, add an nginx `try_files $uri /index.html;` SPA fallback rule.
5. **Probes & smoke test:** Configure platform liveness/readiness probes on `/health` and `/health/ready`, then run `python scripts/mcp_smoke_test.py --base-url https://your-backend.example.com`.
6. **Dataset integrity:** Never modify files under `data/twiggy_genie_v1/`.
