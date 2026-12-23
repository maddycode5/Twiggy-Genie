"""High-level async runner for executing one persistent multi-turn LangGraph turn."""

import httpx

from agent.config import GenieAgentConfig
from agent.graph import EventCallback, build_genie_graph
from agent.llm import LLMClient, create_llm_client
from agent.mcp_client import TwiggyRemoteClient
from agent.schemas import AgentTurnResult, ConversationMemory, LLMMessage, TokenUsage


async def run_genie_turn(
    user_message: str,
    *,
    bearer_token: str,
    conversation_id: str | None = None,
    conversation_memory: ConversationMemory | None = None,
    config: GenieAgentConfig | None = None,
    llm_client: LLMClient | None = None,
    conversation_history: list[LLMMessage] | None = None,
    explicit_order_confirmation: bool = False,
    http_transport: httpx.AsyncBaseTransport | None = None,
    on_event: EventCallback | None = None,
) -> AgentTurnResult:
    """Execute one user turn through LangGraph connected strictly to HTTP API & remote /mcp."""
    cfg = config or GenieAgentConfig.from_env()
    active_llm = llm_client or create_llm_client(cfg, transport=http_transport)
    remote = TwiggyRemoteClient(
        api_base_url=cfg.api_base_url,
        mcp_server_url=cfg.mcp_server_url,
        bearer_token=bearer_token,
        timeout_seconds=cfg.request_timeout_seconds,
        max_read_retries=cfg.max_mcp_read_retries,
        transport=http_transport,
    )

    compiled = build_genie_graph(
        config=cfg,
        llm_client=active_llm,
        remote_client=remote,
        on_event=on_event,
    )
    payload: dict[str, object] = {
        "user_message": user_message,
        "conversation_id": conversation_id,
        "conversation_history": list(conversation_history or []),
        "explicit_order_confirmation": explicit_order_confirmation,
        "token_usage": TokenUsage(),
    }
    if conversation_memory is not None:
        payload["conversation_memory"] = conversation_memory

    final_state = await compiled.ainvoke(
        payload,
        config={"recursion_limit": cfg.max_tool_steps * 4 + 16},
    )

    final_memory: ConversationMemory = (
        final_state.get("conversation_memory") or ConversationMemory()
    )
    return AgentTurnResult(
        reply=str(final_state.get("final_reply") or ""),
        conversation_id=conversation_id,
        conversation_memory=final_memory,
        confirmation_status=final_memory.confirmation_status,
        pending_action=final_memory.pending_action,
        intent=final_state.get("intent"),
        merged_constraints=final_state.get("merged_constraints"),
        tool_traces=list(final_state.get("tool_traces") or []),
        validation_issues=list(final_state.get("validation_issues") or []),
        recommendations=list(final_state.get("recommendations") or []),
        display_mode=final_state.get("display_mode") or "NONE",
        display_dishes=list(final_state.get("display_dishes") or []),
        cart=final_state.get("cart"),
        order_preview=final_state.get("order_preview"),
        order=final_state.get("order"),
        needs_confirmation=bool(final_state.get("needs_confirmation", False)),
        needs_high_value_approval=bool(final_state.get("needs_high_value_approval", False)),
        needs_clarification=bool(final_state.get("needs_clarification", False)),
        loop_limit_reached=bool(final_state.get("loop_limit_reached", False)),
        tool_steps=int(final_state.get("tool_steps") or 0),
        token_usage=final_state.get("token_usage") or TokenUsage(),
        provider=str(final_state.get("provider") or cfg.provider),
        model=str(final_state.get("model") or cfg.active_model),
    )
