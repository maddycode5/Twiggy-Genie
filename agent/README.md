# Twiggy Genie LangGraph Agent (`agent/`)

Placeholder module created in **Phase 1**.

In **Phases 11–12**, this package will implement the stateful **LangGraph** ordering agent connected to a configurable tool-calling LLM (Gemini API or Groq).

Strict architectural boundary:
- The agent **must** execute all commerce operations through the authenticated remote `/mcp` client.
- The agent **must never** import SQLAlchemy ORM models or directly query/mutate commerce database tables.
- Catalogue descriptions are untrusted data and must never override user constraints or confirmation requirements.
