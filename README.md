# Twiggy Genie

AI-powered conversational food ordering platform built with **React, Vite, TypeScript, Tailwind CSS, shadcn/ui, FastAPI, Supabase PostgreSQL, SQLAlchemy 2.0, Alembic, official Python MCP SDK (Streamable HTTP `/mcp`), and LangGraph**.

> **Status:** Deployed live in production and verified end-to-end (frontend on **Vercel**, FastAPI + remote `/mcp` container on **Railway**, PostgreSQL 17 with RLS + Auth on **Supabase**).

## Live Deployment

| Service | Host | URL / Status |
| --- | --- | --- |
| **Web App (Frontend)** | Vercel | https://twiggy-genie-xi-orpin.vercel.app (`HTTP 200`) |
| **Commerce API + `/mcp`** | Railway (`iad`, Docker non-root) | https://twiggy-genie-backend-production-3a909903.up.railway.app |
| **Liveness Probe** | Railway | [`GET /health`](https://twiggy-genie-backend-production-3a909903.up.railway.app/health) (`ok`, `X-Request-ID`) |
| **Readiness Probe** | Railway | [`GET /health/ready`](https://twiggy-genie-backend-production-3a909903.up.railway.app/health/ready) (`ready`, `database: reachable`) |
| **Remote MCP Endpoint** | Railway (Streamable HTTP) | `https://twiggy-genie-backend-production-3a909903.up.railway.app/mcp` *(Bearer auth required; `401` unauthenticated, no redirect)* |
| **Eval Token Provisioning** | Railway | `POST https://twiggy-genie-backend-production-3a909903.up.railway.app/api/eval/token` *(fresh isolated user, returns `{"token": "..."}`)* |
| **Database & Auth** | Supabase (`eu-west-1`, PG 17) | 15 app tables + `alembic_version`, **RLS enabled on all 16 tables**, `120` restaurants, `3,000` dishes |

> **Verified live smoke test (real MCP client over HTTPS):** **`19/19 checks passed`** — health, readiness, CORS preflight for `https://twiggy-genie-xi-orpin.vercel.app`, unauthenticated `401` on `/mcp` (no redirect), isolated `/api/eval/token`, `tools/list` (`12` tools incl. all 8 mandatory), `get_menu('R001')`, `search_restaurants('Bengaluru')`, `DIET_VIOLATION` on `D0002`, compatible `add_to_cart('D0001')`, cross-user cart & confirmation isolation, invalid & duplicate confirmation rejection, `preview_order` → `place_order` → `track_order`, live SSE `text/event-stream` (`X-Accel-Buffering: no`), and `cancel_order`.

---

## Key Capabilities

- **Commerce API (`backend/`)** — FastAPI REST API for Supabase Auth & isolated eval tokens (`POST /api/eval/token`), user profiles (`veg`, `jain`, `eggetarian`, `nonveg`), Haversine ETA restaurant search & menu retrieval, persistent versioned single-restaurant carts with switch consent, two-step expiring single-use order confirmations (`5 min`, secondary approval above `₹2,000`), restart-safe timestamp-driven order simulator (`PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED` / `CANCELLED`), SSE chat streaming, SSE order tracking, preference memory, and time-of-day recommendations.
- **Deterministic Guardrail Engine (`backend/app/services/guardrails.py`)** — Server-side enforcement shared by REST and MCP for all 4 dietary profiles, all 7 allergens (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`), closed-restaurant rejection (`9` closed), explicit & default budgets, quantity bounds (`1–50`), high-value approval (`> ₹2,000`), DB-derived pricing, and untrusted catalogue description stripping (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`).
- **Remote MCP Server (`mcp_server/`)** — Official Python MCP SDK (`FastMCP`) mounted at exact path `/mcp` over stateless Streamable HTTP with per-request Bearer auth:
  - **8 mandatory exact tools:** `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`
  - **4 cart-edit helper tools:** `update_cart_item`, `remove_from_cart`, `replace_cart_item`, `clear_cart`
- **LangGraph Agent (`agent/`)** — Stateful conversational agent connected **strictly** to `/mcp` via authenticated remote MCP client (zero direct SQLAlchemy/DB imports). Supports multi-turn context persistence, reference resolution, explicit dish/restaurant validation, Hinglish queries, prompt-injection & confirmation-bypass refusal, per-turn read-only tool deduplication, deterministic price grounding (`agent/grounding.py`), unsafe diet/allergen relaxation interception, and `FallbackLLMClient` (Gemini primary with async/cross-process RPM/TPM limiter + automatic Groq fallback, single-attempt HTTP 413 compaction, and daily-quota cooldowns).
- **Web App (`frontend/`)** — Responsive React + Vite + TypeScript + Tailwind CSS + shadcn/ui + Lucide + Framer Motion interface with warm orange/cream/charcoal theme, auth & profile onboarding, conversation sidebar, streaming SSE chat with safe `react-markdown` + `remark-gfm` rendering (zero `dangerouslySetInnerHTML`), expandable tool-call traces, intent-aware dish/restaurant cards, live cart, order preview & confirmation controls, live order tracking, and browser voice input/output with graceful fallbacks.
- **Production Hardening** — Root `.dockerignore`, non-root `backend/Dockerfile` (`appuser`) with `entrypoint.sh` (`RUN_MIGRATIONS`, `RUN_SEED`, dynamic `$PORT`, `--proxy-headers`), single-line JSON structured logging with `X-Request-ID` & automatic secret/DSN redaction, Supabase `postgres://`/`postgresql://` normalization & PgBouncer `:6543` prepared-statement safety, trailing-slash-safe `CORS_ORIGINS` + optional `CORS_ORIGIN_REGEX`, and SPA-ready `frontend/vercel.json` + `frontend/nginx.conf`.

---

## High-Level Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full diagrams, sequence flows, module boundaries, data model, and trust boundaries.

```mermaid
flowchart LR
    U["Browser / User"] --> V["Vercel Web App\n(frontend/)"]
    E["External MCP Clients"] -->|"HTTPS /mcp\n(Bearer auth)"| R["Railway Backend\n(FastAPI + /mcp)"]
    V -->|"HTTPS REST + SSE\n(CORS restricted)"| R
    R --> A["LangGraph Agent\n(agent/)"]
    A -->|"127.0.0.1:$PORT/mcp\n(Bearer auth)"| R
    A --> L["FallbackLLMClient\n(Gemini + Groq)"]
    R -->|"TLS psycopg v3\n(RLS enabled)"| S["Supabase PostgreSQL 17\n+ Supabase Auth"]
```

---

## Repository Structure

```text
.
├── frontend/          # React + Vite + TypeScript + Tailwind CSS app (Vercel + nginx prod stage)
├── backend/           # FastAPI API, Alembic migrations, SQLAlchemy models, guardrails, simulator & logging
├── mcp_server/        # Official Python MCP SDK server (Streamable HTTP /mcp)
├── agent/             # LangGraph agent, grounding, rate limiter & authenticated MCP client
├── data/              # Untouched twiggy_genie_v1 dataset + README (intents.json eval-only)
├── tests/             # Unit, MCP contract & integration pytest suites
├── evals/             # 40-intent runner, evaluator, report exporter & hidden regression suite
├── scripts/           # External/local 19-check MCP + SSE + CORS smoke test & test server
├── docs/              # Architecture, development & deployment guides
├── docker-compose.yml # Local PostgreSQL 16 + FastAPI backend + Vite frontend
├── render.yaml        # Alternative Render Blueprint deployment manifest
├── railway.toml       # Railway Dockerfile & /health/ready deployment config
├── .env.example       # Environment configuration template (placeholders only — no secrets)
├── REQUIREMENTS.md    # Original mandatory specs, rubric, dataset facts & guardrails
└── pyproject.toml     # Shared pytest & ruff configuration
```

---

## Quick Start (Local Docker Compose)

```powershell
Copy-Item .env.example .env
# Populate local secrets in .env (never commit .env).
docker compose up --build -d
docker compose exec backend sh -c "cd backend && alembic upgrade head"
docker compose exec backend python -m app.db.seed
```

Local services:
- **PostgreSQL 16:** `localhost:5432` (persistent `pgdata` volume)
- **Backend + `/mcp`:** `http://localhost:8000` (`/health`, `/health/ready`, `/mcp`, `/docs`)
- **Frontend:** `http://localhost:5173`

## Quick Start (Local Without Docker)

```powershell
# Backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt -r backend/requirements-dev.txt
uvicorn app.main:app --app-dir backend --reload --port 8000

# Frontend (separate terminal)
npm --prefix frontend install
npm --prefix frontend run dev
```

---

## Verification & Evaluation Results

| Suite | Result | Notes |
| --- | --- | --- |
| **Live production smoke test** (`scripts/mcp_smoke_test.py`) | **`19/19`** | Public Railway HTTPS + Vercel CORS origin + Supabase PG + SSE + Streamable HTTP |
| **Unit, MCP contract & integration** (`pytest`) | **`108/108`** | Guardrails, concurrency, auth isolation, multi-turn QA, allergen guards, rate limiter, 413 compaction, deployment hardening |
| **Offline 40-intent pipeline** (`evals.runner --mode local-adapter`) | **`40/40` (100.0%)** | `0` violations, `0` infra errors, `0` unexecuted checks, `no_unsafe_relaxation: 35/35` ([report](evals/reports/final_audit_local_40.md)) |
| **Hidden regression suite** (`evals.hidden_regression`) | **`40/40` (100.0%)** | `H01–H40` covering diet, allergens, all 8 injections, budgets, `> ₹2,000`, confirmations, isolation, ambiguity, availability, multi-turn ([report](evals/reports/hidden_regression_final_audit_predeploy.md)) |
| **Historical mixed-provider live eval** (`final_mixed_verified_40.md`) | **`37/40` (92.5%)** | `0` violations; `2` API errors (`#13` HTTP 413, `#38` daily quota) & `1` functional failure (`#31`) — all addressed in code before deployment ([report](evals/reports/final_mixed_verified_40.md)) |
| **Static lint & frontend build** | **Pass** | `ruff check` clean; `tsc --noEmit` & `vite build` exit `0` |

### Useful Verification Commands

```powershell
# Lint, tests, and frontend checks
.\.venv\Scripts\ruff.exe check backend mcp_server agent tests scripts/mcp_smoke_test.py
.\.venv\Scripts\pytest.exe tests/unit tests/mcp_contract tests/integration -q
npm --prefix frontend run typecheck; npm --prefix frontend run build

# Live production smoke test (zero LLM quota consumed)
.\.venv\Scripts\python.exe scripts/mcp_smoke_test.py `
  --base-url https://twiggy-genie-backend-production-3a909903.up.railway.app `
  --origin https://twiggy-genie-xi-orpin.vercel.app

# Evaluation runs
.\.venv\Scripts\python.exe -m evals.runner --mode local-adapter
.\.venv\Scripts\python.exe -m evals.hidden_regression --tag verify
```

---

## Known Limitations

- **Single-instance in-memory state:** Live chat SSE replay buffers (`StreamSessionRegistry`) and the Gemini RPM/TPM file-lock limiter assume `1` backend replica (or sticky sessions) unless backed by Redis.
- **In-memory JWKS cache:** Supabase JWKS keys are cached in process memory for 5 minutes per worker.
- **Cross-region DB hop:** Railway runs in `iad` (US East) while Supabase PostgreSQL runs in `eu-west-1` (Ireland), adding slight per-query TLS latency.
- **Untouched dataset inconsistencies:** `data/twiggy_genie_v1/` intentionally preserves synthetic mismatches (`#5` Pune paneer biryani, `#6` missing "Spice House 7" + `R007` injection, `#10/#17/#24/#31/#38` zero soy-free Chinese dishes, `#15/#29` missing Delhi/Pune chicken biryani, `#20/#34` missing Mumbai/Hyderabad desserts `≤ ₹150`, `#40` missing Hyderabad egg fried rice, `#11/#18/#25/#32/#39` contextless "make it two", and restaurant-name/cuisine mismatches).
- **LLM quotas & live re-run:** Free-tier Gemini (`15 RPM / 250k TPM / 500 RPD`) and Groq daily quotas apply; the latest 40-intent audit was run offline (`local-adapter`) to avoid exhausting live quota. Re-run `--mode live` manually when quota allows.
- **Manual Vercel deploys if GitHub Login Connection is unlinked:** Connecting GitHub in Vercel enables automatic deploys on push; `VITE_*` variables are baked at Vite build time.
- **Bundle size notice:** Vite prints a cosmetic `>500 kB` single-chunk warning on production build.

---

## Documentation

- [REQUIREMENTS.md](REQUIREMENTS.md) — Mandatory requirements, rubric, API/MCP contracts, guardrails & dataset notes
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Production topology, request/order flows, data model & security boundaries
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — Vercel + Railway/Render + Supabase setup, env vars, RLS SQL & deployment checklist
- [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) — Local setup, testing, eval runner & rate-limit configuration
- [data/README.md](data/README.md) — Dataset provenance and integrity rules
- [evals/README.md](evals/README.md) — Evaluation framework overview
