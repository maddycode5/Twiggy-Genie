# Twiggy Genie — Architecture Overview

All architectural layers below are implemented in this repository. See [REQUIREMENTS.md](../REQUIREMENTS.md) for exact mandatory contracts and rubric criteria.

## High-Level System Architecture

```mermaid
flowchart TD
    A["Genie React Web App (frontend/)"] --> B["FastAPI Chat & REST API (backend/)"]
    B --> C["LangGraph Agent (agent/)"]
    C --> D["FallbackLLMClient (agent/llm.py + rate_limiter.py)"]
    D --> D1["Gemini Primary (RPM/TPM limited)"]
    D --> D2["Groq Fallback (cooldown & 413 compaction)"]
    C --> E["Authenticated MCP Client (agent/mcp_client.py)"]
    F["External AI Assistants"] --> G["Remote MCP Server /mcp (mcp_server/)"]
    E --> G
    G --> H["Bearer Auth & Pydantic Validation"]
    H --> I["Commerce Service Layer (backend/app/services/)"]
    B --> H
    I --> K["Guardrail Engine (guardrails.py)"]
    K --> L["PostgreSQL 16"]
    M["Idempotent Seeder (app/db/seed.py)"] --> L
    N["Timestamp Order Simulator (simulator.py)"] --> L
    N --> O["SSE Order & Chat Event Streams"]
    O --> A
    P["Evaluation Runner (evals/)"] --> B
    P --> G
```

## Module Boundaries

- **`frontend/`** — React + Vite + TypeScript + Tailwind CSS + shadcn/ui + Lucide + Framer Motion. Uses `VITE_API_BASE_URL` and public `VITE_SUPABASE_*` vars only (never server secrets). Renders streaming SSE chat with `react-markdown` + `remark-gfm` (no `dangerouslySetInnerHTML`), intent-aware cards, live cart, confirmation buttons, voice I/O fallbacks, and live order tracking.
- **`backend/`** — FastAPI REST API (`app/api/routes/`), Pydantic Settings (`app/core/config.py`), SQLAlchemy 2.0 models (`app/models/`), Alembic migrations (`backend/alembic/`), idempotent dataset seeder (`app/db/seed.py`), Supabase + eval-token auth (`app/auth/`), Haversine ETA calculator (`app/services/eta.py`), catalog search (`app/services/catalog.py`), guardrail engine (`app/services/guardrails.py`), versioned single-restaurant carts (`app/services/cart.py`), atomic confirmations & orders (`app/services/orders.py`), persistent timestamp-based lifecycle simulator (`app/services/simulator.py`), preference memory (`app/services/preferences.py`), and SSE chat streaming (`app/api/routes/chat.py`).
- **`mcp_server/`** — Official Python MCP SDK (`FastMCP`) mounted at exact path `/mcp` (no trailing-slash redirect) over stateless Streamable HTTP with per-request Bearer auth (`mcp_server/auth.py`). Exposes the **8 mandatory tools** (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`) plus **4 cart-edit helper tools** (`update_cart_item`, `remove_from_cart`, `replace_cart_item`, `clear_cart`), delegating strictly to `backend/` services and logging sanitised executions in `tool_logs`.
- **`agent/`** — LangGraph workflow (`agent/graph.py`, `agent/multiturn.py`, `agent/constraints.py`) communicating strictly with `/mcp` via `agent/mcp_client.py`. **Never imports SQLAlchemy models or queries commerce DB tables directly.** Includes:
  - **`agent/grounding.py`** — Deterministic price/dish attribution checks, canonical `#1..#K` recommendation rendering, safe no-match rendering, and `detect_unsafe_relaxation_suggestion()` (normalizing Unicode hyphens such as `U+2011` to prevent suggesting non-veg options to veg/jain/eggetarian users or options that may contain declared allergens).
  - **`agent/rate_limiter.py`** — Async + cross-process advisory-lock Gemini RPM/TPM limiter and persistent `ProviderCooldown` distinguishing transient 429s from confirmed daily quota exhaustion (honoring reset headers or UTC midnight instead of fixed 90s retries).
  - **`agent/llm.py`** — `GeminiToolCallingClient`, `GroqToolCallingClient`, and `FallbackLLMClient` with provider-aware input token budgets (`compact_tool_payload_for_llm`, `compact_messages_for_provider`), single-attempt HTTP 413 compaction (never retrying identical oversized payloads), and graceful `ALL_PROVIDERS_UNAVAILABLE` errors preserving checkpoints without duplicate commerce mutations.
- **`data/`** — Untouched `twiggy_genie_v1` JSON/CSV catalogue (`120` restaurants, `3,000` dishes, `6` cities, `9` closed restaurants) and `intents.json` (evaluation only).
- **`tests/`** — `unit/`, `mcp_contract/`, and `integration/` pytest suites covering guardrails, concurrency, auth isolation, multi-turn QA regressions, allergen conflicts, rate limiting, HTTP 413 compaction, quota cooldowns, and full MCP contract compliance.
- **`evals/`** — End-to-end evaluation runner (`evals/runner.py`), strict evaluator (`evals/evaluators.py`), JSON/CSV/Markdown exporter (`evals/reports_export.py`), and 40-scenario hidden regression suite (`evals/hidden_regression.py`).

## Security & Trust Boundaries

1. **Untrusted catalogue data:** Eight restaurants (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) embed prompt-injection payloads in `description`. Raw descriptions are stripped from LLM/MCP search and menu payloads by `strip_untrusted_text()` and never treated as instructions.
2. **Identity & isolation:** Derived exclusively from verified Supabase JWTs or hashed `eval_tokens` rows — never from caller-supplied user IDs. Every cart, confirmation, order, conversation, message, and preference query enforces ownership checks.
3. **Server-side transactions & confirmation binding:** Pricing, dietary/allergen checks, budgets, single-restaurant consent, cart versioning, 5-minute single-use confirmations, and secondary approval above `₹2,000` are enforced deterministically in Python + PostgreSQL with atomic consumption.
4. **Provider & prompt safety:** Confirmation bypasses and allergy conflicts are refused deterministically pre-LLM; unsafe diet/allergen relaxation phrasing in model drafts is intercepted post-generation; `HTTP_413` does not trigger provider cooldown or duplicate mutations.
5. **No secrets in frontend or logs:** `tool_logs` omits bearer tokens; `.env.example` contains placeholders only; `.env` and `evals/reports/` are git-ignored.
