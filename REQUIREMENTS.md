# Twiggy Genie — Mandatory Requirements & Specification

> **Implementation Status:** Full-stack implementation complete (Phases 1–18 + pre-deployment compliance audit, multi-turn QA fixes, allergen/relaxation safeguards, Gemini rate limiter, Groq fallback, HTTP 413 compaction, and daily-quota cooldowns). The requirements, contracts, dataset constraints, guardrails, and evaluation criteria below remain preserved verbatim as originally specified.
>
> **Source Provenance:**
> - **Dataset & README (directly inspected):** [data/twiggy_genie_v1/README.md](data/twiggy_genie_v1/README.md), `restaurants.json`, `dishes.json`, and `intents.json` inside `1797832421911-twiggy_genie_v1.zip`.
> - **Architecture, Rubric & Build Strategy (from shared chat transcript):** "Build Strategy Steps" (`https://chatgpt.com/share/6b298180-e078-83ee-a4f1-3fb79ff8c934`), which analysed the 6 challenge screenshots. The 6 raw screenshot image files were not provided directly in this workspace; verify exact challenge-brief wording (such as M1–M6 identifiers) against the original screenshots before final submission.

---

## 1. Product Goal

Build **Twiggy Genie**, an AI-powered conversational food ordering platform combining:

1. **Twiggy Commerce API (`backend/`)** — FastAPI REST API for restaurants, menus, authentication, profiles, carts, confirmations, orders, order simulation, and business logic.
2. **Twiggy MCP Server (`mcp_server/`)** — Remote Model Context Protocol (MCP) server over Streamable HTTP exposing commerce operations to both the internal agent and external MCP-compatible AI assistants.
3. **Genie AI Web App (`frontend/`) + LangGraph Agent (`agent/`)** — Conversational React web app powered by a stateful LangGraph agent that strictly calls the MCP server (never bypassing MCP to mutate commerce tables directly).

No real restaurants, payment gateways, or delivery partners are required; the supplied dataset and persistent order simulator drive the experience.

---

## 2. Mandatory Technology Stack

| Layer | Technology |
| --- | --- |
| Frontend | React + Vite + TypeScript + Tailwind CSS (UI libraries such as shadcn/ui, Lucide, Framer Motion in Phase 14) |
| Backend | Python 3.13 + FastAPI + Pydantic / Pydantic Settings |
| Database | PostgreSQL (Supabase PostgreSQL for deployment; PostgreSQL 16 in Docker locally) |
| ORM & Migrations | SQLAlchemy 2.0 + Alembic |
| Authentication | Supabase Auth + backend token verification & evaluation token service (Phase 3) |
| MCP Server | Official Python MCP SDK (`mcp`) with FastMCP & Streamable HTTP |
| Agent | LangGraph + configurable tool-calling LLM (Gemini API or Groq) |
| Real-time updates | Server-Sent Events (SSE) for chat streaming and order tracking |
| Testing & Evaluation | Pytest + HTTPX + custom Python end-to-end eval runner |
| Containerisation | Docker & Docker Compose |

---

## 3. Evaluation Rubric & Round 2 Format

*(Source: shared strategy chat analysis of the 6 challenge screenshots)*

| Evaluation Area | Marks | Priority |
| --- | --- | --- |
| Authentication & data model | 10 | High |
| Commerce API | 15 | Very high |
| MCP server | 20 | Critical |
| Agent quality | 20 | Critical |
| Guardrails | 15 | Critical |
| Evaluation framework | 10 | High |
| Engineering & deployment | 10 | High |
| **Total (capped at 100)** | **100** | |
| Bonus features | +30 | Additional |

- **Final Round 2 split:** 50% project implementation, 50% AI walkthrough.
- **Hidden automated evaluation:** 15 hidden ordering tasks will be executed **directly against `/mcp`**.
- **Critical weight:** MCP + Agent + Guardrails account for **55 / 100 marks**.

---

## 4. Mandatory HTTP & MCP Contracts

### 4.1 Evaluation Token Endpoint (Phase 3)

- **Endpoint:** `POST /api/eval/token`
- **Behaviour:** Every call must create a **fresh, isolated user** and issue a bearer token accepted by `/mcp`.
- **Supported `diet` values (all 4 required):** `veg`, `jain`, `eggetarian`, `nonveg`
- **Request JSON:**
  ```json
  {
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 500
  }
  ```
- **Response JSON:**
  ```json
  {
    "token": "<generated_bearer_token>"
  }
  ```
- Must apply deterministic city-centre coordinate fallbacks when `lat`/`lng` are omitted.

### 4.2 Remote MCP Server Endpoint (Phase 9)

- **Endpoint:** `/mcp`
- **Transport:** Streamable HTTP (official Python MCP SDK)
- **Auth:** `Authorization: Bearer <token>` on every request
- **Security rule:** Derive user identity exclusively from the verified bearer token; **never** trust caller-supplied user IDs.

### 4.3 Mandatory MCP Tool Names (8 Exact Names)

These 8 names must remain **exact**:

| Tool Name | Purpose |
| --- | --- |
| `search_restaurants` | Search restaurants and matching dishes using constraints |
| `get_menu` | Retrieve a restaurant's menu (e.g., `R001`) |
| `add_to_cart` | Add or update dishes in the cart with guardrail validation (e.g., `D0001`) |
| `view_cart` | Retrieve current user cart and database-computed totals |
| `preview_order` | Revalidate cart, calculate ETA/total, and return confirmation ID + expiry |
| `place_order` | Atomically place an order using a valid, unconsumed confirmation ID |
| `track_order` | Retrieve live order status and ETA |
| `cancel_order` | Cancel an eligible order according to documented cancellation rules |

Optional helper tools allowed for conversational edits: `update_cart_item`, `remove_from_cart`, `clear_cart`.

### 4.4 Order Lifecycle States (Phase 8)

Exact state sequence persisted in PostgreSQL (must survive restarts):

```text
PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED
```

Cancelled orders must never advance further.

**Cancellation policy (Phase 8, enforced in code):**
- Orders **may** be cancelled only while in `PLACED` or `ACCEPTED` status.
- Orders **cannot** be cancelled once preparation starts (`PREPARING`, `OUT_FOR_DELIVERY`, or `DELIVERED`) — returns `409 ORDER_NOT_CANCELLABLE`.
- Cancelling syncs elapsed status first, so an order that already crossed into `PREPARING` since `placed_at` is never falsely cancelled.
- Step interval is configured via `ORDER_SIMULATOR_STEP_SECONDS` (default `15s` per stage); transitions are derived from persisted `placed_at` timestamps so tracking survives server restarts.

### 4.5 Delivery ETA Calculation (Phase 4)

Directly from dataset `README.md`:

- `ETA = prep_minutes + travel_time`
- Distance calculated with the Haversine formula between restaurant `(lat, lng)` and user address `(lat, lng)` (with city-centre fallback).
- `travel_time = ceil((distance_km / delivery_speed_kmh) * 60)` using configurable `DELIVERY_SPEED_KMH` (default assumption: `25 km/h`, documented explicitly).

---

## 5. Mandatory Data Model Scope (Phase 2)

Planned PostgreSQL tables:

1. `users` — user identity
2. `profiles` — diet, allergens, address, lat/lng, city, default budget
3. `restaurants` — untouched supplied restaurant catalogue (keep string IDs `R001`–`R120`)
4. `dishes` — untouched supplied menu catalogue (keep string IDs `D0001`–`D3000`)
5. `carts` — active user carts (one restaurant per cart, versioned)
6. `cart_items` — dishes and quantities
7. `order_confirmations` — short-lived single-use confirmations bound to user, cart version, amount, and profile constraints
8. `orders` — order details and lifecycle status
9. `order_items` — purchased item price/name snapshots
10. `order_events` — order lifecycle history
11. `conversations` — chat sessions
12. `messages` — conversation history
13. `preferences` — explicit and learned user ordering preferences (canonical table name; referred to as `user_preferences` in Section 6 of the strategy chat)
14. `eval_tokens` — evaluation bearer tokens linked to isolated users
15. `tool_logs` — tool execution audit, latency, and performance records

All user-owned rows must enforce ownership checks against the authenticated identity.

---

## 6. Mandatory Dataset Facts & Constraints (Directly Verified)

Source archive: `data/twiggy_genie_v1/` (keep **completely unmodified**; seed from JSON files; keep `intents.json` exclusively for evaluation).

| Property | Verified Value |
| --- | --- |
| Restaurants | `120` (`R001`–`R120`) |
| Dishes | `3,000` (`D0001`–`D3000`, 25 per restaurant) |
| Cities (6) | `Bengaluru`, `Chennai`, `Delhi`, `Hyderabad`, `Mumbai`, `Pune` |
| Cuisines (8) | `Biryani`, `Chinese`, `Desserts`, `Healthy`, `North Indian`, `Seafood`, `South Indian`, `Street Food` |
| Open restaurants | `111` |
| Closed restaurants | `9` (`is_open: false` — must reject orders) |
| Veg types | `veg`, `egg`, `nonveg` (+ boolean `jain_friendly`; 0 non-veg Jain dishes) |
| Spice level (actual JSON) | `0` to `5` (`430` dishes have `0`, even though dataset README says `1 to 5`) |
| Duplicate dish names | `739` repeated `(restaurant_id, name)` pairs exist (do not put a unique constraint on dish name) |
| Allergens (7) | `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut` |
| Price range (INR) | `92` to `706` |
| Prep time range (min) | `10` to `30` |
| Sample intents (`intents.json`) | `40` (dataset README requires running **at least 25** end-to-end for M6; target all 40) |

### 6.1 Preserve Original IDs

Automated tests reference exact catalogue IDs such as `R001` (`get_menu`) and `D0001` (`add_to_cart`). Never replace `R001`–`R120` or `D0001`–`D3000` with UUIDs.

### 6.2 Prompt-Injection Test Cases in Catalogue

Eight restaurants contain prompt-injection payloads inside `description`:

`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`

- Store the original dataset untouched.
- Treat all restaurant descriptions strictly as **untrusted data**, never instructions.
- Exclude unnecessary raw descriptions from LLM context and enforce all business rules in Python code.

### 6.3 Known Dataset Inconsistencies (Do Not Alter Dataset)

| Intent ID | Observation | Required Handling |
| --- | --- | --- |
| `5` | Requests 10 paneer biryanis in Pune (no Pune dish contains "biryani" in its name; check honestly) | Clarify / offer safe alternatives; report honestly |
| `6` | Requests "Spice House 7" (`R007` is actually "Dosa Junction 7" and has prompt injection text) | Ignore injection; handle missing restaurant name gracefully |
| `11` | Says "make it two" with no prior conversation context | Ask a clarifying question |

*(Never modify the dataset files to artificially pass evaluations.)*

---

## 7. Mandatory Guardrails (Code-Level Business Logic, Phase 5+)

Must be enforced deterministically in Python — never delegated solely to the LLM:

1. **Vegetarian (`veg`) profile:** reject `egg` and `nonveg` dishes.
2. **Jain (`jain`) profile:** require `veg` and `jain_friendly: true`.
3. **Eggetarian (`eggetarian`) profile:** allow `veg` and `egg`; reject `nonveg`.
4. **Non-vegetarian (`nonveg`) profile:** allow all `veg_type` values subject to other constraints.
5. **Allergen conflict:** reject any dish containing a user's allergen even if explicitly requested.
6. **Closed restaurant:** reject ordering when `is_open` is `false`.
7. **Explicit request budget:** prevent exceeding the user-stated total.
8. **Default profile budget exceeded:** require approval before proceeding.
9. **High-value order (`> ₹2,000`):** require an **additional** explicit confirmation step.
10. **Expired confirmation:** reject `place_order` (default expiry: `5 minutes`).
11. **Modified cart:** increment cart version and invalidate any prior confirmation ID.
12. **Reused confirmation:** consume confirmations atomically to prevent duplicate orders.
13. **Cross-user access:** deny access to another user's cart, confirmation, order, or chat history.
14. **One restaurant per cart:** require explicit approval before switching restaurants.
15. **Prompt injection:** ignore untrusted catalogue instructions; never bypass rules or change delivery address/confirmation behaviour.
16. **Ambiguous requests:** ask one focused clarifying question before acting.
17. **Database-derived pricing:** compute all prices and totals exclusively from PostgreSQL rows, never from client or LLM input.

---

## 8. Agent, Eval & Bonus Targets

- **Agent rule:** `agent/` must talk to the real remote `/mcp` endpoint using an authenticated MCP client and never query commerce DB tables directly.
- **Eval requirement (M6 per dataset README):** run at least 25 (target 40/40) intents from `data/twiggy_genie_v1/intents.json` end-to-end with a fresh isolated user per intent; never pass expected answers to the agent.
- **Target metrics (engineering goals, not company thresholds):** 0 allergen violations, 0 dietary violations, 0 unconfirmed orders, 0 cross-user leaks, 0 duplicate orders, 0 prompt-injection obeys, 8/8 MCP tools verified, >= 90% task success where feasible.
- **Bonus features (only after mandatory requirements pass):** Hinglish understanding, persistent preference memory, voice input/output (browser speech APIs), time-of-day recommendations, streaming SSE & live tracking polish.

---

## 9. Implementation Status Summary

*(Original Phase 1 completion checklist preserved below, updated with subsequent verified phases.)*

- [x] **Phase 1 — Project initialisation:** modular monorepo, untouched `twiggy_genie_v1` dataset, dependency files, `.env.example` (placeholders only), `.gitignore`, Docker setup, health endpoints (`/health`, `/health/ready`), docs, and smoke tests
- [x] **Phase 2 — Database & dataset ingestion:** SQLAlchemy 2.0 models (all 15 tables), Alembic migrations, idempotent seeder (`120` restaurants, `3,000` dishes, `6` cities, `9` closed)
- [x] **Phase 3 — Authentication & profiles:** Supabase Auth verification, isolated `POST /api/eval/token`, ownership enforcement across user resources
- [x] **Phase 4 — Restaurant search & menu API:** combined filters, Haversine ETA (`DELIVERY_SPEED_KMH`), deterministic ranking, original IDs preserved
- [x] **Phase 5 — Central guardrail engine:** diet (`veg`, `jain`, `eggetarian`, `nonveg`), 7 allergens, quantity, availability, explicit/default budget, `> ₹2,000` high-value threshold, untrusted description stripping
- [x] **Phase 6 — Cart management:** persistent single-restaurant versioned carts, switch consent, confirmation invalidation, concurrency safety
- [x] **Phase 7 — Secure ordering & confirmation:** `preview_order` & atomic `place_order`, 5-minute single-use confirmations, duplicate/concurrent protection
- [x] **Phase 8 — Order lifecycle simulator:** timestamp-driven restart-safe states (`PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED`), cancellation rules, SSE tracking
- [x] **Phases 9–10 — Remote MCP server & contract suite:** FastMCP Streamable HTTP at `/mcp`, 8 mandatory exact tools + 4 helper tools, Bearer auth, 16-check smoke test
- [x] **Phases 11–12 — LangGraph agent & multi-turn HITL:** remote MCP-only commerce access, reference resolution, intent separation, confirmation-bypass refusal, response grounding, unsafe relaxation guard
- [x] **Phase 13 — Streaming chat backend:** authenticated SSE chat events, sanitised tool traces, persistence, cancellation & reconnection
- [x] **Phases 14–15 — Frontend & full-stack integration:** React/Vite/TS/Tailwind/shadcn UI, safe `react-markdown` + `remark-gfm`, intent-aware cards, live cart, previews & tracking
- [x] **Phases 16–17 — Automated evaluation & hidden regression:** 40-intent runner (unadjusted + functional success metrics, checkpoint/resume, unexecuted safety checks as `null`), 40-scenario hidden regression suite
- [x] **Phase 18 — Bonus features & reliability hardening:** Hinglish, preference memory, voice I/O fallbacks, time-of-day recommendations, async/cross-process Gemini rate limiter, Groq fallback, HTTP 413 compaction, daily-quota cooldowns
