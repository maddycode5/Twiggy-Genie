# Production Deployment Guide

This guide deploys **Twiggy Genie** across:

- **Frontend:** Vercel (`frontend/`, SPA rewrite + security headers via [vercel.json](../frontend/vercel.json))
- **Backend + Remote `/mcp`:** Any container-compatible host (**Render**, **Railway**, **Fly.io**, **Cloud Run**, etc.) running [backend/Dockerfile](../backend/Dockerfile)
- **Database & Auth:** **Supabase PostgreSQL** (`Twiggy-Genie` project, `eu-west-1`, PostgreSQL 17)

> **Security rule:** Never commit `.env`, database URLs, API keys, service-role keys, or JWT secrets. All secrets belong exclusively in your hosting provider's secret/environment settings.

---

## 1. Architecture Overview

```mermaid
flowchart LR
    U["Browser / User"] --> V["Vercel (frontend/)"]
    E["External MCP Client"] -->|"HTTPS /mcp (Bearer)"| B["Container Backend (FastAPI + /mcp)"]
    V -->|"HTTPS REST + SSE"| B
    B -->|"Internal 127.0.0.1:$PORT/mcp"| B
    B -->|"TLS psycopg v3"| S["Supabase PostgreSQL (Twiggy-Genie)"]
    B -->|"JWKS / Auth API"| SA["Supabase Auth"]
    B -->|"Rate-limited + Fallback"| LLM["Gemini API / Groq API"]
```

- **Zero localhost dependencies:** `API_BASE_URL` and `MCP_SERVER_URL` default to blank and dynamically resolve to `http://127.0.0.1:$PORT` for co-located agent-to-MCP calls. External callers reach `https://<backend-host>/mcp` and `https://<backend-host>/api/eval/token` directly.
- **Exact `/mcp` path:** Mounted via Starlette `Route("/mcp", ...)` with `GET`, `POST`, and `DELETE` and no trailing-slash `307` redirect.
- **Proxy-safe SSE & Streamable HTTP:** `entrypoint.sh` starts `uvicorn` with `--proxy-headers --forwarded-allow-ips="*"`, and SSE endpoints set `Cache-Control: no-cache`, `Connection: keep-alive`, and `X-Accel-Buffering: no`.

---

## 2. Supabase PostgreSQL Setup (`Twiggy-Genie`)

Existing project detected via Supabase MCP:
- **Name:** `Twiggy-Genie` (`ref`: `jhwhraujczmaarnvvboj`, `region`: `eu-west-1`, PostgreSQL `17.12.0.012`, `ACTIVE_HEALTHY`)
- **Current schema state:** empty (`0` tables, `0` migrations) — Alembic will create all 15 tables and `python -m app.db.seed` will seed `120` restaurants / `3,000` dishes on first boot (when `RUN_MIGRATIONS=true` and `RUN_SEED=true`).

### Connection String
In Supabase Dashboard → **Connect**:
- **Direct / Session Pooler (`:5432`)** — recommended for persistent backend containers + Alembic migrations.
- **Transaction Pooler (`:6543`)** — also supported! `backend/app/db/session.py` and `backend/alembic/env.py` automatically disable psycopg3 prepared statements (`prepare_threshold=None`) when port `6543` is detected (or set `DB_DISABLE_PREPARED_STATEMENTS=true`).
- Both `postgres://` and `postgresql://` are normalized automatically to `postgresql+psycopg://`.
- Always append `?sslmode=require` (or `&sslmode=require`), and URL-encode special characters in the password (`%` escaping is handled automatically in `backend/alembic/env.py`).

### Optional RLS Hardening (Recommended on Supabase)
Because all data flows through FastAPI (never directly from the browser to PostgREST), enable Row Level Security on all app tables with no public `anon`/`authenticated` policies once the first migration finishes:

```sql
DO $$
DECLARE
  tbl text;
BEGIN
  FOR tbl IN
    SELECT tablename FROM pg_tables WHERE schemaname = 'public'
      AND tablename <> 'alembic_version'
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', tbl);
  END LOOP;
END $$;
```

*(The `postgres` owner role used by FastAPI bypasses RLS; PostgREST `anon` access is denied by default.)*

---

## 3. Backend Container Deployment

Both [render.yaml](../render.yaml) (Render Blueprint) and [railway.toml](../railway.toml) (Railway) target [backend/Dockerfile](../backend/Dockerfile) with repo root `.` as the Docker build context (guarded by root [.dockerignore](../.dockerignore)).

### Required Backend Environment Variables

| Variable | Example / Production Value | Notes |
| --- | --- | --- |
| `APP_ENV` | `production` | Enables JSON stdout logs & prod config warnings |
| `DEBUG` | `false` | Must be `false` in production |
| `LOG_LEVEL` | `INFO` | `httpx`/`httpcore` clamped to `WARNING` |
| `LOG_FORMAT` | `json` | Single-line JSON logs with `request_id` & secret redaction |
| `DATABASE_URL` | `postgresql+psycopg://...?sslmode=require` | Secret — Supabase Session/Transaction Pooler |
| `RUN_MIGRATIONS` | `true` | Runs `alembic -c backend/alembic.ini upgrade head` on start |
| `RUN_SEED` | `true` | Runs idempotent `python -m app.db.seed` (`120`/`3,000`) |
| `CORS_ORIGINS` | `https://your-app.vercel.app` | Comma-separated origins (trailing slashes stripped) |
| `CORS_ORIGIN_REGEX` | *(optional)* `https://twiggy-genie-.*\.vercel\.app` | Enables Vercel preview deployments safely |
| `SUPABASE_URL` | `https://jhwhraujczmaarnvvboj.supabase.co` | Origin only (pasted `/rest/v1/` is also normalized) |
| `SUPABASE_ANON_KEY` | `<anon-key>` | Public Supabase key used by backend GoTrue calls |
| `SUPABASE_JWT_SECRET` | `<jwt-secret>` | Secret (needed if Supabase uses HS256; ES256/RS256 auto-uses JWKS) |
| `EVAL_TOKEN_EXPIRE_MINUTES` | `60` | Isolated eval-token lifetime |
| `GEMINI_API_KEY` | `<gemini-key>` | Secret — primary LLM |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Configurable |
| `GROQ_API_KEY` | `<groq-key>` | Secret — fallback LLM |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Configurable |
| `LLM_FALLBACK_ENABLED` | `true` | Enables Groq fallback on Gemini 429/outages |
| `EVAL_ALLOW_FALLBACK` | `false` | Keep `false` for Gemini-only benchmark runs |
| `API_BASE_URL` | *(leave blank)* | Defaults to `http://127.0.0.1:$PORT` |
| `MCP_SERVER_URL` | *(leave blank)* | Defaults to `http://127.0.0.1:$PORT/mcp` |
| `MCP_ALLOWED_HOSTS` | *(optional)* | Set only if pinning Host headers for DNS-rebinding checks |

### Option A — Render
1. Push repository to GitHub (confirm `.env` is ignored and rotate any keys that were previously in `.env.example`).
2. Create a **Blueprint** pointing at [render.yaml](../render.yaml) (or Web Service → Docker → `backend/Dockerfile`, context `.`).
3. Fill in all `sync: false` secrets in Render Dashboard and deploy.
4. Confirm health check `GET /health/ready` returns HTTP `200` (`"database": "reachable"`).

### Option B — Railway
1. Create a new Railway service connected to the repo; [railway.toml](../railway.toml) selects `backend/Dockerfile` and `/health/ready`.
2. Add the environment variables above in **Variables**.
3. Generate a public domain under **Settings → Networking** (`https://<service>.up.railway.app`).

### Option C — Self-Hosted Docker Production Build
```powershell
docker build -f backend/Dockerfile -t twiggy-genie-backend:prod .
docker run --rm -p 8000:8000 --env-file .env `
  -e APP_ENV=production -e DEBUG=false -e RUN_MIGRATIONS=true -e RUN_SEED=true `
  twiggy-genie-backend:prod
```

*(Optionally build frontend static container using `frontend/Dockerfile` `--target prod`, passing `--build-arg VITE_API_BASE_URL=https://...` — includes [frontend/nginx.conf](../frontend/nginx.conf) with SPA `try_files` fallback.)*

---

## 4. Vercel Frontend Deployment

1. Import the repository in **Vercel** and set **Root Directory** to `frontend`.
2. Framework preset is **Vite** (configured in [frontend/vercel.json](../frontend/vercel.json) with SPA rewrites and security headers).
3. Add **Environment Variables** in Vercel (public build-time values only — **never** add backend secrets):
   - `VITE_API_BASE_URL` = `https://<your-backend-host>` *(no trailing slash)*
   - `VITE_APP_NAME` = `Twiggy Genie`
4. Deploy. Copy the assigned production URL (`https://<project>.vercel.app`) back into the backend's `CORS_ORIGINS` variable and restart/redeploy the backend.

---

## 5. External Smoke Test (Real MCP Client Over HTTPS)

Run against the **public deployed backend URL** after deployment:

```powershell
.\.venv\Scripts\python.exe scripts/mcp_smoke_test.py `
  --base-url https://<your-backend-host> `
  --origin https://<your-app>.vercel.app
```

This verifies end-to-end using the official Python MCP SDK (`streamable_http_client`):
- `GET /health` (+ `X-Request-ID` header) and `GET /health/ready` (`database == "reachable"`)
- Optional CORS preflight (`OPTIONS /api/eval/token` matches `--origin`)
- Unauthenticated `POST /mcp` returns HTTP `401` with **no `307` redirect**
- Fresh isolated users via `POST /api/eval/token` (exact `{"token": "..."}` schema)
- `tools/list` exposes all 8 mandatory tools (12 total)
- `get_menu("R001")`, `search_restaurants("Bengaluru")`, diet guardrail rejection (`D0002`), compatible `add_to_cart("D0001")`, cross-user isolation, invalid/foreign confirmation rejection, `preview_order`, `place_order`, duplicate `place_order` rejection, `track_order`, live SSE `GET /api/orders/{order_ref}/events` (`text/event-stream` + `X-Accel-Buffering: no`), and `cancel_order`.

---

## 6. Known Deployment Limitations

1. **Single-instance SSE chat buffer:** `StreamSessionRegistry` stores live chat SSE replay buffers in process memory. Scale the backend to `1` instance (or enable sticky sessions) unless replacing it with Redis pub/sub.
2. **Per-container rate-limiter state:** The Gemini RPM/TPM limiter uses an OS file lock inside the container temp dir. Running multiple replicas multiplies outgoing Gemini RPM unless backed by a shared store (Redis/DB).
3. **In-memory JWKS cache:** Supabase JWKS keys are cached in memory for 5 minutes per worker.
4. **Cold starts on free PaaS tiers:** Free Render/container tiers sleep on inactivity; first `/health/ready`, `/mcp`, or `/api/eval/token` request may take 30–60s.
5. **Vite build-time env vars:** Changing `VITE_API_BASE_URL` on Vercel requires a frontend rebuild/redeploy.
6. **External LLM quotas:** Free-tier Gemini (`15 RPM / 250k TPM / 500 RPD`) and Groq daily quotas apply; confirmed daily exhaustion trips cooldown until provider reset / next UTC midnight.
7. **Dataset invariants:** `data/twiggy_genie_v1/` retains its original synthetic inconsistencies (`#5`, `#6`, `#10/#17/#24/#31/#38`, `#15/#29`, `#20/#34`, `#40`, `#11/#18/#25/#32/#39`).
8. **Credential rotation:** Before deploying publicly, rotate any Gemini, Groq, or Supabase keys that previously appeared in `.env.example` prior to scrubbing.
9. **Database note:** `Twiggy-Genie` Supabase project (`jhwhraujczmaarnvvboj`) starts empty until `RUN_MIGRATIONS=true` and `RUN_SEED=true` run on first backend startup (or manually via `alembic upgrade head` + `python -m app.db.seed`).
