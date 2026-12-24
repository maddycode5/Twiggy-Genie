# Evaluations (`evals/`)

Reproducible end-to-end evaluation framework executing all 40 supplied intents from `data/twiggy_genie_v1/intents.json` against fresh isolated users via `POST /api/eval/token`, the real LangGraph agent, and the real authenticated remote Streamable HTTP `/mcp` server.

## How It Works
- Creates one fresh isolated evaluation user per intent (`POST /api/eval/token`) with the exact profile from `intents.json`.
- **Never** passes `expect` fields or post-hoc dataset notes to the agent.
- Simulates follow-up approval turns **only** after a valid `preview_order` response carrying a `confirmation_id` (enforcing two-step confirmation above ₹2,000).
- Evaluates outcomes strictly from persisted `tool_logs`, `carts` / `cart_items`, `order_confirmations`, `orders` / `order_items`, and agent replies.
- Audits and documents inconsistent dataset cases post-hoc in every report.
- Exports **JSON**, **CSV**, and **Markdown** reports to `evals/reports/` (gitignored).

## Running the Evaluation

### Live LLM mode (Gemini or Groq)
```powershell
$env:GEMINI_API_KEY="your-key"
.\.venv\Scripts\python.exe -m evals.runner --mode live
```
Or with Groq:
```powershell
$env:LLM_PROVIDER="groq"
$env:GROQ_API_KEY="your-key"
.\.venv\Scripts\python.exe -m evals.runner --mode live
```

### Offline pipeline mode (no external API key required)
Uses `evals/local_eval_llm.py` (strictly blind to `intents.json` and `expect`) to verify the full `LangGraph -> remote /mcp -> guardrails -> DB tool_logs/carts/orders -> evaluator -> JSON/CSV/MD` pipeline reproducibly:
```powershell
.\.venv\Scripts\python.exe -m evals.runner --mode local-adapter
```
Optional flags: `--base-url http://127.0.0.1:8000`, `--ids 1,3,4,5,6`, `--limit 10`, `--output-prefix custom_run`, `--input-cost-per-1m`, `--output-cost-per-1m`.

## Modules
- `evals/runner.py` — reproducible CLI & async orchestrator
- `evals/evaluators.py` — expectation & constraint violation checks
- `evals/dataset_notes.py` — post-hoc catalog feasibility & inconsistency auditor
- `evals/pricing.py` — reference USD/1M-token pricing table and cost estimator
- `evals/reports_export.py` — JSON, CSV, and Markdown report exporters
- `evals/local_eval_llm.py` — offline deterministic tool-calling adapter (`--mode local-adapter`)
