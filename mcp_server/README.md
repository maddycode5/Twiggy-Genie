# Twiggy Genie Remote MCP Server (`mcp_server/`)

Implemented remote Model Context Protocol (MCP) server using the **official Python MCP SDK (`mcp` / `FastMCP`)** over stateless **Streamable HTTP** at exact path **`/mcp`** (supporting `GET`, `POST`, and `DELETE` with no trailing-slash `307` redirect).

- **Live production endpoint:** `https://twiggy-genie-backend-production-3a909903.up.railway.app/mcp`
- **Authentication:** `Authorization: Bearer <token>` required on every request (accepts Supabase Auth JWTs and isolated `eval_tokens` from `POST /api/eval/token`). Missing/invalid tokens return HTTP `401`.
- **Identity & safety:** User identity is derived strictly from the verified bearer token via `ContextVar` isolation (`MCPAuthASGIApp`) — caller-supplied user IDs are never accepted. All tools reuse `backend/app/services/` and the central guardrail engine, and write sanitised audit entries to `tool_logs` (never logging bearer tokens).

## Exposed Tools (12 Total)

### Mandatory Exact Tools (8)

1. `search_restaurants` — Search restaurants & dishes with diet, Jain, allergen, spice, price, rating, availability, and Haversine ETA filters (profile rules merged strictest-wins)
2. `get_menu` — Retrieve a restaurant's menu by original ID (e.g. `R001`) with untrusted raw descriptions stripped
3. `add_to_cart` — Add a dish (e.g. `D0001`) with full guardrail enforcement; requires `confirm_switch_restaurant=true` before switching restaurants
4. `view_cart` — Return current user cart with DB-computed prices, totals, ETA, and version
5. `preview_order` — Revalidate cart and return itemised summary, DB total, ETA, 5-minute single-use `confirmation_id`, and high-value/budget flags
6. `place_order` — Atomically place an order from a valid unconsumed `confirmation_id`; enforces `high_value_approved=true` above `₹2,000` and `default_budget_approved=true` over default budget
7. `track_order` — Return live order lifecycle status (`PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED`, or `CANCELLED`), ETA, and events
8. `cancel_order` — Cancel an owned order only while in `PLACED` or `ACCEPTED` status (refused once `PREPARING`)

### Cart-Edit Helper Tools (4)

- `update_cart_item` — Set exact quantity (`1–50`) of a dish already in the cart
- `remove_from_cart` — Remove a dish from the cart
- `replace_cart_item` — Substitute an existing cart item with another validated dish
- `clear_cart` — Remove all items from the cart

## Module Overview

| File | Responsibility |
| --- | --- |
| [server.py](server.py) | `FastMCP` factory registering all 12 tools, structured `ToolError` JSON mapping, `tool_logs` auditing, and optional `MCP_ALLOWED_HOSTS` DNS-rebinding protection |
| [auth.py](auth.py) | `MCPAuthASGIApp` verifying per-request Bearer tokens via shared backend auth logic and isolating request state via `ContextVar` |
| [context.py](context.py) | Per-request `MCPRequestContext` getter/setter/reset helpers |
| [schemas.py](schemas.py) | Typed Pydantic input/error schemas (`MCPConstraintsInput`, `MCPStructuredError`) |

## Verification

```powershell
# Contract & live integration tests
.\.venv\Scripts\pytest.exe tests/mcp_contract tests/integration -q

# Live 19-check production smoke test (zero LLM quota consumed)
.\.venv\Scripts\python.exe scripts/mcp_smoke_test.py `
  --base-url https://twiggy-genie-backend-production-3a909903.up.railway.app `
  --origin https://twiggy-genie-xi-orpin.vercel.app
```

Verified result against production: **`19/19 checks passed`**. See [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) and [docs/DEPLOYMENT.md](../docs/DEPLOYMENT.md) for full details.
