# Twiggy Genie LangGraph Agent (`agent/`)

Implemented stateful **LangGraph** food-ordering agent connected to configurable tool-calling LLMs (**Gemini** primary + **Groq** fallback) and authenticated **strictly** to the remote Streamable HTTP `/mcp` server.

## Strict Architectural Boundary

- All commerce reads and mutations go through [mcp_client.py](mcp_client.py) over authenticated `/mcp` (`Authorization: Bearer <token>`).
- Zero SQLAlchemy ORM, `psycopg`, or `backend/app.*` imports anywhere in `agent/`.
- Restaurant `description` fields are treated strictly as untrusted data and stripped server-side before reaching LLM context.

## Module Overview

| File | Responsibility |
| --- | --- |
| [config.py](config.py) | `GenieAgentConfig` loaded from environment variables (provider, models, tool-step cap, RPM/TPM limits, cooldowns, high-value threshold) |
| [schemas.py](schemas.py) | Typed Pydantic schemas for agent state, intents, pending actions, recommendations, and tool traces (no DB imports) |
| [prompts.py](prompts.py) | System prompts enforcing grounded answers, explicit confirmation rules, and zero relaxation of diet/allergen restrictions |
| [mcp_client.py](mcp_client.py) | Authenticated remote MCP client over Streamable HTTP with bounded read-only retries |
| [constraints.py](constraints.py) | Deterministic constraint merging (`strictest-wins`), pre-LLM explicit allergen conflict detection (7 allergens, English/Hinglish aliases, false-positive guards), and confirmation-bypass detection |
| [grounding.py](grounding.py) | Monetary attribution checks against structured DB/tool results, canonical `#1..#K` Markdown renderers, safe zero-match replies, and `detect_unsafe_relaxation_suggestion()` (normalizing Unicode hyphens such as `U+2011`) |
| [multiturn.py](multiturn.py) | Persistent multi-turn state, reference resolution (`cheapest`, `first`, `second`, `make it two`, `remove that`), explicit dish/restaurant precedence, and deterministic pending cart-replacement approval/rejection handling |
| [graph.py](graph.py) | LangGraph workflow with bounded `AGENT_MAX_TOOL_STEPS`, per-turn read-only tool deduplication, HITL order confirmation gates, and post-generation unsafe-relaxation replacement |
| [rate_limiter.py](rate_limiter.py) | Async + cross-process advisory-lock Gemini RPM/TPM limiter (`12 RPM`, `200,000 TPM`, `5s` min interval) and persistent `ProviderCooldown` separating transient `429`s (`90s`) from confirmed daily quota exhaustion |
| [llm.py](llm.py) | `GeminiToolCallingClient`, `GroqToolCallingClient`, and `FallbackLLMClient` with provider-aware input token compaction (`compact_tool_payload_for_llm`, `compact_messages_for_provider`), single-attempt HTTP `413` compaction, and `ALL_PROVIDERS_UNAVAILABLE` handling |
| [runner.py](runner.py) | High-level `run_genie_turn()` entrypoint consumed by FastAPI SSE streaming (`backend/app/api/routes/chat.py`) and `evals/runner.py` |

## Testing

```powershell
.\.venv\Scripts\pytest.exe tests/unit/test_agent.py tests/unit/test_multiturn_agent.py tests/unit/test_nine_issues_regression.py tests/unit/test_allergen_conflict_guard.py tests/unit/test_rate_limiter_and_fallback.py tests/unit/test_final_compliance_audit.py -q
```

See [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) for the full system topology and ordering sequence diagram.
