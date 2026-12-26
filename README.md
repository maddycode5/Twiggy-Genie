# Twiggy Genie

AI-powered food ordering platform built with **React, Vite, TypeScript, Tailwind CSS, shadcn/ui, FastAPI, PostgreSQL 16, SQLAlchemy 2.0, Alembic, official Python MCP SDK (Streamable HTTP `/mcp`), and LangGraph**.

> **Status:** Full-stack implementation complete and pre-deployment audit complete (Phases 1–18 implemented, plus multi-turn QA fixes, Gemini rate limiter & Groq fallback, HTTP 413 context compaction, daily-quota cooldowns, and deterministic dietary/allergen relaxation guards). See [REQUIREMENTS.md](REQUIREMENTS.md) for all mandatory requirements and evaluation criteria.

## Key Capabilities

- **Commerce API (`backend/`)** — FastAPI REST API for Supabase Auth & isolated eval tokens (`POST /api/eval/token`), user profiles, Haversine ETA restaurant search & menu retrieval, persistent versioned single-restaurant carts, two-step expiring single-use order confirmations (extra approval `> ₹2,000`), restart-safe timestamp-driven order simulator (`PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED` / `CANCELLED`), SSE chat streaming, SSE order tracking, and preference memory.
- **Deterministic Guardrail Engine (`backend/app/services/guardrails.py`)** — Enforces all 4 dietary profiles (`veg`, `jain`, `eggetarian`, `nonveg`), all 7 allergens (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`), closed-restaurant rejection, explicit & default budgets, quantity bounds (`1–50`), high-value approval (`> ₹2,000`), cross-restaurant switch consent, DB-derived pricing, and untrusted catalogue description stripping.
- **Remote MCP Server (`mcp_server/`)** — Official Python MCP SDK (`FastMCP`) mounted over Streamable HTTP at `/mcp` with per-request Bearer authentication. Exposes the **8 mandatory exact tools** (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`) plus **4 cart-edit helper tools** (`update_cart_item`, `remove_from_cart`, `replace_cart_item`, `clear_cart`).
- **LangGraph Agent (`agent/`)** — Stateful conversational agent connected strictly via authenticated remote MCP client (zero direct commerce DB imports). Supports multi-turn context persistence, reference resolution, explicit dish/restaurant verification, Hinglish understanding, prompt-injection & confirmation-bypass refusal, read-only tool deduplication, deterministic price grounding (`agent/grounding.py`), unsafe-relaxation blocking, and `FallbackLLMClient` (Gemini primary with async/cross-process RPM/TPM limiter + automatic Groq fallback and daily-quota cooldowns).
- **Web App (`frontend/`)** — Responsive React + Vite + TypeScript + Tailwind CSS UI featuring warm orange/cream/charcoal theming, auth & profile onboarding, conversation sidebar, streaming SSE chat with safe `react-markdown` + `remark-gfm` rendering, expandable tool traces, live cart, order previews & confirmation actions, live order tracking, voice I/O with graceful fallbacks, and time-of-day recommendations.
- **Evaluation & Regression Suites (`evals/`, `tests/`)** — End-to-end 40-intent evaluation runner (`intents.json` never leaked to agent, fresh isolated user per intent, checkpoint/resume, unadjusted + functional success metrics), 40-scenario hidden regression suite, MCP Streamable HTTP smoke test, and unit/integration/contract pytest suites.

## Repository Structure

```text
.
├── frontend/          # React + Vite + TypeScript + Tailwind CSS web app
├── backend/           # FastAPI Commerce API, Alembic migrations, SQLAlchemy models, guardrails & simulator
├── mcp_server/        # Official Python MCP SDK server (Streamable HTTP /mcp)
├── agent/             # LangGraph agent, grounding, rate limiter & authenticated MCP client
├── data/              # Untouched twiggy_genie_v1 dataset + README (intents.json eval-only)
├── tests/             # Unit, MCP contract, and integration test suites
├── evals/             # 40-intent runner, evaluator, report exporter & hidden regression suite
├── scripts/           # Dataset seeder verification & reproducible MCP smoke test
├── docs/              # Architecture and development/deployment guides
├── docker-compose.yml # PostgreSQL 16 + FastAPI backend + Vite frontend
├── .env.example       # Environment configuration template (placeholders only — no secrets)
├── REQUIREMENTS.md    # Mandatory specs, rubric, dataset facts & guardrails
└── pyproject.toml     # Shared pytest & ruff configuration
```

## Quick Start (Docker Compose — Recommended)

```powershell
Copy-Item .env.example .env
# Fill in your GEMINI_API_KEY (and optional GROQ_API_KEY / Supabase vars) in .env
docker compose up --build -d
```

Services:
- PostgreSQL 16: `localhost:5432` (persistent `pgdata` volume)
- FastAPI Backend + `/mcp`: `http://localhost:8000` (`GET /health`, `GET /health/ready`, `POST /mcp`, `GET /docs`)
- Frontend Dev Server: `http://localhost:5173`

Run Alembic migrations and idempotent seeding inside the backend container if initializing a fresh database:

```powershell
docker compose exec backend alembic -c backend/alembic.ini upgrade head
docker compose exec backend python -m app.db.seed
```

## Quick Start (Local Without Docker)

1. **Backend (FastAPI + `/mcp`):**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r backend/requirements.txt -r backend/requirements-dev.txt
   uvicorn app.main:app --app-dir backend --reload --port 8000
   ```
2. **Frontend (React + Vite + Tailwind):**
   ```powershell
   npm --prefix frontend install
   npm --prefix frontend run dev
   ```

## Evaluation Metrics & Provider Fallback

- **Evaluation integrity:** `evals/reports/` reports the **unadjusted** `task_success_rate_pct` alongside a separate supplementary `functional_success_rate_pct` (excluding infrastructure/API errors). If an API error prevents execution before any turn runs, expected safety checks are recorded as `null` (`unexecuted`), never `true`.
- **Historical verified mixed-provider snapshot (`evals/reports/final_mixed_verified_40.json`):** `37/40` (`92.5%` unadjusted), `0` guardrail violations, `2` API errors (`#13` Groq HTTP 413, `#38` Groq daily quota 429), and `1` functional failure (`#31`). Pre-deployment fixes address HTTP 413 context compaction, daily-quota cooldowns, and unsafe diet/allergen relaxation replies (`#24`, `#27`, `#31`).
- **Rate limiting & fallback:** Gemini calls are gated by `GEMINI_MAX_RPM=12`, `GEMINI_MAX_TPM=200000`, and `GEMINI_MIN_REQUEST_INTERVAL=5` with async and cross-process file-lock synchronization. App traffic falls back to Groq (`LLM_FALLBACK_ENABLED=true`); Gemini-only benchmark runs default to `EVAL_ALLOW_FALLBACK=false`. Confirmed daily quota exhaustion trips a provider cooldown until reset / next UTC midnight rather than retrying every 90 seconds.

## Known Limitations

- **Untouched dataset inconsistencies:** `data/twiggy_genie_v1/` intentionally retains synthetic mismatches (`#5` Pune paneer biryani, `#6` missing "Spice House 7" + `R007` injection text, `#10/#17/#24/#31/#38` zero soy-free Chinese dishes, `#15/#29` missing Delhi/Pune chicken biryani, `#20/#34` missing Mumbai/Hyderabad desserts `≤ ₹150`, `#40` missing Hyderabad egg fried rice, `#11/#18/#25/#32/#39` contextless "make it two", synthetic restaurant-name/cuisine mismatches).
- **Live LLM re-run:** Final pre-deployment verification executes offline suites only to avoid consuming live Gemini/Groq quota automatically; run live/mixed evals manually when ready.
- **Production frontend Docker stage:** `frontend/Dockerfile` `prod` serves static assets via `nginx:1.27-alpine` without a custom SPA `try_files $uri /index.html;` config; add an nginx config if serving deep-linked routes directly from that container (Vercel/Netlify handle SPA fallback via host config). Vite `VITE_*` variables are baked at build time.
- **Bundle size notice:** Vite warns about a >500 kB JS chunk (cosmetic; no build error).

## Documentation

- [REQUIREMENTS.md](REQUIREMENTS.md) — Mandatory requirements, API/MCP contracts, guardrails, and dataset notes
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Implemented architecture, grounding, rate limiting & trust boundaries
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — Production deployment (Vercel + container backend + Supabase PostgreSQL), external smoke test & limitations
- [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) — Testing, MCP smoke test, eval runner, fallback env vars & deployment checklist
- [data/README.md](data/README.md) — Dataset provenance and integrity rules
- [evals/README.md](evals/README.md) — Evaluation framework overview
