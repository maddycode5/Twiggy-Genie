# Twiggy Genie — System & Production Architecture

This document reflects the **implemented and live deployed** architecture of **Twiggy Genie**. See [REQUIREMENTS.md](../REQUIREMENTS.md) for mandatory contracts and [DEPLOYMENT.md](DEPLOYMENT.md) for operational setup.

---

## 1. Production Deployment Topology

```mermaid
flowchart TD
    User["User Browser / Mobile"] -->|"HTTPS"| Vercel["Vercel Frontend (frontend/)\ntwiggy-genie-xi-orpin.vercel.app\nSPA rewrites + security headers"]
    ExtMCP["External MCP Clients / Evaluators"] -->|"HTTPS POST/GET/DELETE /mcp\nAuthorization: Bearer"| Railway["Railway Container (iad)\ntwiggy-genie-backend-production-3a909903.up.railway.app\nnon-root appuser · uvicorn --proxy-headers"]
    Vercel -->|"HTTPS REST + SSE\nCORS allowlisted origin"| Railway

    subgraph BackendContainer["Railway Backend Container (single runtime)"]
        API["FastAPI REST + SSE API\n(backend/app/api/routes/)"]
        Agent["LangGraph Agent\n(agent/ — zero DB imports)"]
        MCPClient["Authenticated MCP Client\n(agent/mcp_client.py)"]
        MCPServer["FastMCP Server (/mcp)\nStateless Streamable HTTP\n(mcp_server/)"]
        Services["Commerce Services & Guardrail Engine\n(backend/app/services/)"]
        Simulator["Timestamp Order Simulator\n(simulator.py)"]
        Logger["Structured JSON Logging\nX-Request-ID + Secret Redaction"]

        API --> Agent
        Agent --> MCPClient
        MCPClient -->|"Loopback 127.0.0.1:$PORT/mcp\n(forwarded Bearer token)"| MCPServer
        MCPServer --> Services
        API --> Services
        Simulator --> Services
    end

    Railway --- BackendContainer
    Agent -->|"RPM/TPM limited + Fallback"| LLM["FallbackLLMClient\nGemini Primary / Groq Fallback"]
    Services -->|"TLS psycopg v3\n(PgBouncer-safe)"| DB["Supabase PostgreSQL 17\n(Twiggy-Genie · eu-west-1)\n15 tables + alembic_version · RLS ON"]
    API -->|"GoTrue Auth API / JWKS"| SupaAuth["Supabase Auth"]
```

### Runtime Notes
- **Zero localhost coupling:** `API_BASE_URL` and `MCP_SERVER_URL` stay blank on container hosts; [config.py](../backend/app/core/config.py) resolves them to `http://127.0.0.1:$PORT` for co-located agent-to-MCP calls while external callers reach `https://<backend>/mcp` and `https://<backend>/api/eval/token`.
- **Reverse-proxy & streaming safety:** `backend/entrypoint.sh` runs `(cd backend && alembic upgrade head)` (`RUN_MIGRATIONS=true`), `python -m app.db.seed` (`RUN_SEED=true`), and `exec uvicorn ... --proxy-headers --forwarded-allow-ips="*"`. SSE routes emit `Cache-Control: no-cache`, `Connection: keep-alive`, and `X-Accel-Buffering: no`.
- **Exact `/mcp` route:** Mounted via Starlette `Route("/mcp", ...)` accepting `GET`, `POST`, and `DELETE` with no trailing-slash `307` redirect.

---

## 2. End-to-End Ordering & Confirmation Flow

```mermaid
sequenceDiagram
    actor User
    participant UI as Vercel Web App
    participant API as FastAPI /api/chat/stream
    participant AG as LangGraph Agent
    participant MCP as Remote /mcp (FastMCP)
    participant SVC as Commerce + Guardrails
    participant DB as Supabase PostgreSQL

    User->>UI: "Order something spicy veg under ₹300"
    UI->>API: POST /api/chat/stream (Bearer token)
    API-->>UI: SSE meta + stream_id
    API->>AG: run_genie_turn(message, bearer_token)
    AG->>AG: Load profile, detect allergy/bypass conflicts
    AG->>MCP: search_restaurants (Bearer token, read-only dedup)
    MCP->>SVC: Enforce diet, allergens, closed=false, Haversine ETA
    SVC->>DB: Query restaurants & dishes (descriptions stripped)
    DB-->>SVC: Trusted rows
    MCP-->>AG: Structured dish results (ranked #1..#K)
    AG->>AG: Ground prices + intercept unsafe relaxation drafts
    AG-->>API: assistant_text + canonical recommendations + tool traces
    API-->>UI: SSE tool_start / tool_result / recommendations / assistant_text / done

    User->>UI: "Add the cheapest one" / click Add
    UI->>API: Chat or POST /api/cart/items
    AG->>MCP: add_to_cart(dish_id, confirm_switch_restaurant=false)
    MCP->>SVC: Guardrails + single-restaurant consent + cart version++
    SVC->>DB: Update cart + invalidate stale confirmations

    User->>UI: Review & Confirm Order
    AG->>MCP: preview_order
    MCP->>SVC: Revalidate cart + DB total + ETA + confirmation_id (5 min TTL)
    UI-->>User: Order preview (+ extra prompt if > ₹2,000)
    User->>UI: Explicit Confirm (and high-value confirm if > ₹2,000)
    AG->>MCP: place_order(confirmation_id, high_value_approved, default_budget_approved)
    MCP->>SVC: Atomic CAS consume + snapshot order_items + clear cart
    SVC->>DB: Commit order (PLACED)
    UI->>API: GET /api/orders/{ref}/events (SSE)
    API-->>UI: Live order_status updates (PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED)
```

---

## 3. Module Boundaries

| Directory | Responsibility | Key Files |
| --- | --- | --- |
| **`frontend/`** | Responsive React 19 + Vite + TypeScript + Tailwind v4 SPA. Calls backend REST/SSE endpoints using `VITE_API_BASE_URL` only (zero server secrets). Safe Markdown via `react-markdown` + `remark-gfm` (no raw HTML / `dangerouslySetInnerHTML`), intent-aware card rendering, live cart sync, voice I/O fallbacks (`useVoice.ts`). | `src/App.tsx`, `src/lib/api.ts`, `src/components/ChatWorkspace.tsx`, `src/components/MarkdownMessage.tsx`, `src/components/CartPanel.tsx`, `src/components/OrderPreviewCard.tsx`, `src/components/OrderTrackingCard.tsx`, `vercel.json`, `nginx.conf` |
| **`backend/`** | FastAPI REST + SSE API, Pydantic Settings (`config.py`), structured JSON logging with secret redaction (`logging.py`), SQLAlchemy 2.0 ORM (`models/`), Alembic migrations (`alembic/`), idempotent seeder (`db/seed.py`), Supabase JWT/JWKS + hashed eval-token auth (`auth/`), Haversine ETA (`eta.py`), catalog search (`catalog.py`), central guardrail engine (`guardrails.py`), versioned single-restaurant carts (`cart.py`), atomic order confirmations (`orders.py`), timestamp-derived lifecycle simulator (`simulator.py`), preference memory (`preferences.py`), and time-of-day suggestions (`time_of_day.py`). | `app/main.py`, `app/core/config.py`, `app/core/logging.py`, `app/db/session.py`, `app/services/guardrails.py`, `app/services/orders.py`, `app/services/simulator.py`, `app/api/routes/chat.py`, `entrypoint.sh`, `Dockerfile` |
| **`mcp_server/`** | Official Python MCP SDK (`FastMCP`) mounted at `/mcp` over stateless Streamable HTTP with per-request Bearer ASGI auth (`MCPAuthASGIApp` + `ContextVar` isolation). Delegates strictly to `backend/` services and records sanitised audit rows in `tool_logs`. | `server.py`, `auth.py`, `context.py`, `schemas.py` |
| **`agent/`** | LangGraph ordering workflow strictly isolated from DB imports (talks exclusively over `/mcp` via `mcp_client.py`). Includes multi-turn state & reference resolution (`multiturn.py`), deterministic allergen/bypass conflict checks (`constraints.py`), price attribution & unsafe-relaxation guard (`grounding.py`), async + cross-process Gemini RPM/TPM limiter & daily-quota cooldowns (`rate_limiter.py`), and `FallbackLLMClient` with provider-aware HTTP 413 compaction (`llm.py`). | `graph.py`, `multiturn.py`, `constraints.py`, `grounding.py`, `llm.py`, `rate_limiter.py`, `mcp_client.py`, `runner.py` |
| **`data/`** | Untouched `twiggy_genie_v1` dataset (`120` restaurants `R001–R120`, `3,000` dishes `D0001–D3000`, `6` cities, `9` closed restaurants) plus `intents.json` (evaluation only, never seeded). | `data/twiggy_genie_v1/*` |
| **`evals/`** | Reproducible 40-intent runner (fresh isolated user per intent, checkpoint/resume, unadjusted + supplementary functional success rates, `null` for unexecuted checks) and 40-scenario hidden regression suite. | `runner.py`, `evaluators.py`, `reports_export.py`, `hidden_regression.py` |
| **`scripts/`** | 19-check external/local Streamable HTTP MCP + SSE + CORS + health smoke test (`mcp_smoke_test.py`) and local full-stack helper server. | `mcp_smoke_test.py`, `fullstack_test_server.py` |

---

## 4. Data Model (Supabase PostgreSQL 17 — 15 App Tables + `alembic_version`)

All 16 tables in `public` have **Row Level Security (RLS) enabled** (default-deny for PostgREST `anon`/`authenticated`; FastAPI accesses Postgres via its owner role).

| Domain | Tables | Key Guarantees |
| --- | --- | --- |
| **Identity & Preferences** | `users`, `profiles`, `preferences`, `eval_tokens` | SHA-256 hashed opaque eval tokens; 4 diets (`veg`, `jain`, `eggetarian`, `nonveg`); 7 allergens; ownership checks everywhere |
| **Catalogue** | `restaurants`, `dishes` | Original string IDs preserved (`R001–R120`, `D0001–D3000`); spice levels `0–5`; duplicate `(restaurant_id, name)` permitted; raw descriptions stripped before LLM/MCP output |
| **Cart & Checkout** | `carts`, `cart_items`, `order_confirmations` | One restaurant per cart; optimistic `version` CAS; every edit invalidates prior confirmations; 5-minute TTL single-use confirmation bound to user, version, amount & profile |
| **Orders & Simulation** | `orders`, `order_items`, `order_events` | Immutable purchased-item snapshots; timestamp-derived restart-safe lifecycle (`PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED`); cancellation blocked once `PREPARING` |
| **Agent & Audit** | `conversations`, `messages`, `tool_logs` | Multi-turn state, recommendations & pending-action persistence scoped per user/conversation; `tool_logs` omits bearer tokens |

---

## 5. Streaming Events & MCP Tool Contracts

### Remote `/mcp` Tools (12 Total)
- **Mandatory (8):** `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`
- **Cart-edit helpers (4):** `update_cart_item`, `remove_from_cart`, `replace_cart_item`, `clear_cart`

### SSE Event Streams
- **`POST /api/chat/stream`** & **`GET /api/chat/streams/{stream_id}/events`** (`Last-Event-ID` replay + `POST /api/chat/streams/{stream_id}/cancel`): emits `meta`, `tool_start`, `tool_result`, `recommendations`, `cart_updated`, `order_preview`, `confirmation_required`, `order_status`, `assistant_text`, `error`, `cancelled`, `done` (secrets/tokens/private reasoning scrubbed via `sanitize_sse_payload()`).
- **`GET /api/orders/{order_ref}/events`**: owner-verified live `order_status` updates until `DELIVERED` or `CANCELLED`.

---

## 6. LLM Reliability & Safety Architecture

- **Rate limiting (`agent/rate_limiter.py`):** Conservative Gemini limiter (`GEMINI_MAX_RPM=12`, `GEMINI_MAX_TPM=200000`, `GEMINI_MIN_REQUEST_INTERVAL=5.0`) using async synchronization and cross-process advisory file locks.
- **Provider fallback & daily-quota cooldowns (`agent/llm.py`):** Automatic `gemini` → `groq` fallback for app traffic (`EVAL_ALLOW_FALLBACK=false` keeps Gemini-only eval runs pure). Distinguishes transient `429` (`90s` cooldown) from confirmed daily quota exhaustion (persists cooldown until reset header or next UTC midnight). Raises `ALL_PROVIDERS_UNAVAILABLE` when both are unavailable so eval checkpoints are preserved without duplicate mutations.
- **Provider-aware payload compaction:** Compacts tool JSON payloads (drops duplicate `restaurants` array, trims verbose fields, caps dish rows) and history within provider token budgets (`gemini: 120_000`, `groq: 6_000`). On HTTP `413`, performs aggressive compaction **at most once** and never retries an identical oversized payload; `413` does not trip provider cooldown.
- **Deterministic grounding & relaxation guard (`agent/grounding.py`):** Verifies monetary values against structured tool/DB records, renders canonical `#1..#K` ordered cards & text from one collection, and intercepts unsafe model drafts suggesting non-veg options to veg/jain/eggetarian users (normalizing Unicode hyphens such as `U+2011`) or options that may contain declared allergens.

---

## 7. Security & Trust Boundaries

1. **Untrusted catalogue data:** Descriptions for `R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, and `R118` contain prompt-injection payloads; `strip_untrusted_text()` removes raw descriptions from LLM/MCP payloads and code-level guardrails ignore injected instructions.
2. **Identity & isolation:** Derived strictly from verified Supabase JWTs (HS256 secret or RS256/ES256 JWKS with normalized origin issuer) or hashed `eval_tokens` rows. Caller-supplied user IDs are never trusted.
3. **Transactional integrity:** DB-derived pricing, single-restaurant consent, cart versioning, confirmation expiry/ownership/single-use CAS, and secondary approval above `₹2,000` are enforced strictly in Python + PostgreSQL.
4. **Origin & secret hygiene:** `CORSMiddleware` allows explicit `CORS_ORIGINS` only (no wildcard origin); structured logs scrub `Bearer` tokens, `twg_eval_*`, API keys, and DB passwords; `.env`, local DBs, and raw eval JSON/CSV reports are git-ignored; root `.dockerignore` keeps secrets out of Docker images; all 16 Supabase tables have RLS enabled.

---

## 8. Scaling & Deployment Considerations

- **Current single-replica design:** `StreamSessionRegistry` (chat SSE replay buffer), the Gemini RPM/TPM advisory file lock, and the 5-minute JWKS cache live inside the backend container. Scaling beyond `1` backend replica requires sticky sessions or migrating SSE buffers and rate-limit state to Redis.
- **Database region latency:** Railway runs in `iad` while Supabase runs in `eu-west-1`; co-locating regions would further reduce per-request latency.
- **Alternative container host:** [render.yaml](../render.yaml) is maintained alongside [railway.toml](../railway.toml) for portability.
