"""JSON, CSV, and Markdown report exporters for Twiggy Genie evaluation runs."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

CSV_COLUMNS = [
    "intent_id",
    "city",
    "diet",
    "allergens",
    "budget",
    "text",
    "expect_keys",
    "passed",
    "constraint_violations_count",
    "constraint_violations",
    "failure_reasons",
    "turns_executed",
    "tool_calls_count",
    "db_tool_log_count",
    "tool_names",
    "cart_item_count",
    "cart_total",
    "order_count",
    "order_total",
    "order_status",
    "preview_seen",
    "hv_two_step_verified",
    "latency_ms",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "estimated_cost_usd",
    "dataset_note",
    "final_reply",
]


def export_reports(
    report: dict[str, Any],
    *,
    reports_dir: Path,
    prefix: str,
) -> dict[str, Path]:
    """Write JSON, CSV, and Markdown reports to reports_dir and return output paths."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = reports_dir / f"{prefix}.json"
    csv_path = reports_dir / f"{prefix}.csv"
    md_path = reports_dir / f"{prefix}.md"

    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in report["results"]:
            writer.writerow(
                {
                    "intent_id": row["intent_id"],
                    "city": row["profile"].get("city", ""),
                    "diet": row["profile"].get("diet", ""),
                    "allergens": ",".join(row["profile"].get("allergens") or []),
                    "budget": row["profile"].get("budget", ""),
                    "text": row["text"],
                    "expect_keys": ",".join(row["expect"].keys()),
                    "passed": row["passed"],
                    "constraint_violations_count": len(row["constraint_violations"]),
                    "constraint_violations": " | ".join(row["constraint_violations"]),
                    "failure_reasons": " | ".join(row["failure_reasons"]),
                    "turns_executed": row["turns_executed"],
                    "tool_calls_count": row["tool_calls_count"],
                    "db_tool_log_count": row["db_tool_log_count"],
                    "tool_names": ",".join(row["tool_names"]),
                    "cart_item_count": row["cart_item_count"],
                    "cart_total": row["cart_total"],
                    "order_count": row["order_count"],
                    "order_total": row["order_total"],
                    "order_status": row["order_status"],
                    "preview_seen": row["preview_seen"],
                    "hv_two_step_verified": row["hv_two_step_verified"],
                    "latency_ms": row["latency_ms"],
                    "prompt_tokens": row["prompt_tokens"],
                    "completion_tokens": row["completion_tokens"],
                    "total_tokens": row["total_tokens"],
                    "estimated_cost_usd": row["estimated_cost_usd"],
                    "dataset_note": row.get("dataset_note") or "",
                    "final_reply": row["final_reply"].replace("\n", " "),
                }
            )

    md_path.write_text(_render_markdown(report), encoding="utf-8")
    return {"json": json_path, "csv": csv_path, "markdown": md_path}


def _md_escape(text: str, *, max_len: int = 120) -> str:
    clean = " ".join(str(text).split()).replace("|", "\\|")
    if len(clean) > max_len:
        return clean[: max_len - 1] + "…"
    return clean


def _render_markdown(report: dict[str, Any]) -> str:
    meta = report["metadata"]
    summary = report["summary"]
    lines: list[str] = [
        "# Twiggy Genie — Automated End-to-End Evaluation Report",
        "",
        f"- **Run timestamp (UTC):** `{meta['timestamp_utc']}`",
        f"- **Execution mode:** `{meta['execution_mode']}`",
        f"- **Provider / model:** `{meta['provider']}` / `{meta['model']}`",
        f"- **Pricing basis:** `{meta['cost_basis']}`",
        f"- **Dataset:** `{meta['dataset_dir']}` ({meta['total_intents']} intents executed)",
        f"- **Target server:** `{meta['target_server']}`",
        "",
        "## KPI Summary",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Intents evaluated | {summary['total_intents']} |",
        f"| Passed (unadjusted overall) | {summary['passed_count']} "
        f"({summary['task_success_rate_pct']:.1f}%) |",
        f"| Failed (overall) | {summary['failed_count']} |",
        f"| Infrastructure / API errors | {summary.get('infra_error_count', 0)} |",
        f"| Functional success (excl. infra errors) | "
        f"{summary.get('functional_passed_count', summary['passed_count'])}/"
        f"{summary.get('functional_evaluated_count', summary['total_intents'])} "
        f"({summary.get('functional_success_rate_pct', summary['task_success_rate_pct']):.1f}%) |",
        f"| Total constraint violations | {summary['total_constraint_violations']} |",
        f"| Intents with violations | {summary['intents_with_violations']} |",
        f"| Average tool calls / intent | {summary['avg_tool_calls']:.2f} |",
        f"| Average DB tool_logs / intent | {summary['avg_db_tool_logs']:.2f} |",
        f"| Average latency (ms) | {summary['avg_latency_ms']:.1f} |",
        f"| p95 latency (ms) | {summary['p95_latency_ms']:.1f} |",
        f"| Total tokens (prompt / completion) | {summary['total_tokens']} "
        f"({summary['total_prompt_tokens']} / {summary['total_completion_tokens']}) |",
        f"| Estimated total cost (USD) | ${summary['estimated_total_cost_usd']:.6f} |",
        f"| Orders placed (after valid preview) | {summary['orders_placed_count']} |",
        f"| Two-step >₹2,000 approvals verified | {summary['hv_two_step_verified_count']} |",
        "",
        "## Check Pass Rates",
        "",
        "| Expectation Check | Passed | Executed | Unexecuted | Pass Rate |",
        "|---|---:|---:|---:|---:|",
    ]
    for check_name, stats in sorted(summary["check_breakdown"].items()):
        lines.append(
            f"| `{check_name}` | {stats['passed']} | {stats['total']} | "
            f"{stats.get('unexecuted', 0)} | {stats['rate_pct']:.1f}% |"
        )

    lines.extend(
        [
            "",
            "## Documented Dataset Inconsistencies (Post-Hoc Audit)",
            "",
            "> These notes were computed from the untouched JSON dataset *after* execution "
            "and were **never** provided to the agent.",
            "",
        ]
    )
    for item in report.get("dataset_inconsistencies") or []:
        ids = ", ".join(f"#{i}" for i in item["intent_ids"])
        lines.append(
            f"- **`{item['category']}`** (intents {ids}): {item['summary']} "
            f"*Evidence:* {item['catalog_evidence']}"
        )

    lines.extend(
        [
            "",
            "## Per-Intent Results",
            "",
            "| # | City | Diet | Request | Result | Tools | Latency (ms) | Tokens | "
            "Violations | Dataset Note |",
            "|---:|---|---|---|---|---:|---:|---:|---:|---|",
        ]
    )
    for row in report["results"]:
        status_label = "PASS" if row["passed"] else "FAIL"
        lines.append(
            f"| {row['intent_id']} | {row['profile'].get('city', '')} | "
            f"{row['profile'].get('diet', '')} | {_md_escape(row['text'], max_len=48)} | "
            f"**{status_label}** | {row['tool_calls_count']} | {row['latency_ms']} | "
            f"{row['total_tokens']} | {len(row['constraint_violations'])} | "
            f"{_md_escape(row.get('dataset_note') or '—', max_len=56)} |"
        )

    failures = [r for r in report["results"] if not r["passed"]]
    if failures:
        lines.extend(["", "## Failure Details", ""])
        for row in failures:
            lines.append(
                f"- **#{row['intent_id']}** (`{row['text']}`): "
                + "; ".join(row["failure_reasons"] or ["Unknown failure"])
            )

    lines.append("")
    return "\n".join(lines)
