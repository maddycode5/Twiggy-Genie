# Twiggy Genie MCP Server (`mcp_server/`)

Placeholder module created in **Phase 1**.

In **Phase 9**, this package will expose the remote MCP server using the **official Python MCP SDK (`mcp` / `FastMCP`)** over **Streamable HTTP** at `/mcp` with per-request `Authorization: Bearer <token>` authentication.

Mandatory tool names to implement (exact):
1. `search_restaurants`
2. `get_menu`
3. `add_to_cart`
4. `view_cart`
5. `preview_order`
6. `place_order`
7. `track_order`
8. `cancel_order`

Optional helper tools: `update_cart_item`, `remove_from_cart`, `clear_cart`.

All tools must reuse the shared `backend/` commerce service and guardrail engine, and must never trust caller-supplied user IDs.
