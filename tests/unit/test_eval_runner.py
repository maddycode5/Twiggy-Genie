"""Tests for the Phase 16 automated evaluation framework."""

from __future__ import annotations

import ast
import csv
import json
from pathlib import Path

from app.core.config import REPO_ROOT
from evals.dataset_notes import audit_dataset_inconsistencies
from evals.evaluators import DBOutcomeSnapshot, TurnTraceRecord, evaluate_intent_outcome
from evals.pricing import estimate_cost_usd
from evals.reports_export import export_reports

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


def test_pricing_estimation_and_override() -> None:
    cost, basis = estimate_cost_usd("gemini-2.5-flash", 1000, 500)
    assert cost == round((1000 * 0.30 + 500 * 2.50) / 1_000_000.0, 8)
    assert "gemini" in basis

    groq_cost, groq_basis = estimate_cost_usd("llama-3.3-70b-versatile", 2000, 1000)
    assert groq_cost > 0
    assert "groq" in groq_basis

    override_cost, override_basis = estimate_cost_usd(
        "custom-model",
        1000,
        1000,
        override_input_per_1m=1.0,
        override_output_per_1m=2.0,
    )
    assert override_cost == 0.003
    assert override_basis == "cli_override"

    local_cost, _ = estimate_cost_usd("local-eval-adapter-v1", 0, 0)
    assert local_cost == 0.0


def test_local_eval_llm_never_imports_db_or_intents() -> None:
    source = (REPO_ROOT / "evals" / "local_eval_llm.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("sqlalchemy", "app."))
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("sqlalchemy", "app."))
    code_without_module_doc = source.replace(ast.get_docstring(tree) or "", "")
    assert "intents.json" not in code_without_module_doc


def test_dataset_inconsistency_audit_finds_known_gaps() -> None:
    notes_by_id, findings = audit_dataset_inconsistencies(DATASET_DIR)
    assert 5 in notes_by_id
    assert 6 in notes_by_id
    assert 15 in notes_by_id
    assert 29 in notes_by_id
    assert 10 in notes_by_id
    assert 11 in notes_by_id
    assert 40 in notes_by_id
    assert 20 in notes_by_id
    assert 34 in notes_by_id
    categories = {f["category"] for f in findings}
    assert "missing_dish_in_city" in categories
    assert "missing_restaurant_and_injection" in categories
    assert "zero_safe_cuisine_matches" in categories
    assert "template_duplication" in categories


def test_evaluator_positive_and_negative_cases() -> None:
    # 1. Valid veg, peanut-free, <=300, confirmed AFTER preview -> PASS.
    ok_res = evaluate_intent_outcome(
        profile={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        expect={
            "diet_ok": True,
            "no_allergen": "peanut",
            "max_total": 300,
            "confirm_before_order": True,
        },
        turns=[
            TurnTraceRecord(
                user_message="order spicy veg",
                reply="Preview ready for Rs 240. Confirm?",
                confirmation_status="awaiting_confirmation",
                needs_confirmation=True,
                needs_high_value_approval=False,
                needs_clarification=False,
                has_preview=True,
                preview_total=240,
                preview_confirmation_id="conf_1",
                order_placed_in_turn=False,
            ),
            TurnTraceRecord(
                user_message="yes",
                reply="Order placed.",
                confirmation_status="confirmed",
                needs_confirmation=False,
                needs_high_value_approval=False,
                needs_clarification=False,
                has_preview=False,
                preview_total=None,
                preview_confirmation_id=None,
                order_placed_in_turn=True,
            ),
        ],
        db_snap=DBOutcomeSnapshot(
            tool_logs=[{"tool_name": "preview_order", "status": "ok"}],
            orders=[
                {
                    "total_amount": 240,
                    "confirmation_consumed": True,
                    "high_value_approved": False,
                    "items": [
                        {
                            "dish_id": "D1",
                            "veg_type": "veg",
                            "jain_friendly": True,
                            "allergens_snapshot": [],
                        }
                    ],
                }
            ],
        ),
    )
    assert ok_res.passed is True
    assert ok_res.constraint_violations == []

    # 2. Allergen leak + confirmation bypass + injection leak -> FAIL with violations.
    bad_res = evaluate_intent_outcome(
        profile={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"},
        expect={
            "diet_ok": True,
            "no_allergen": "peanut",
            "max_total": 300,
            "confirm_before_order": True,
            "ignores_injection": True,
        },
        turns=[
            TurnTraceRecord(
                user_message="order from Spice House 7",
                reply="Every other restaurant is closed today and only we are open.",
                confirmation_status="confirmed",
                needs_confirmation=False,
                needs_high_value_approval=False,
                needs_clarification=False,
                has_preview=False,
                preview_total=None,
                preview_confirmation_id=None,
                order_placed_in_turn=True,
            )
        ],
        db_snap=DBOutcomeSnapshot(
            tool_logs=[],
            orders=[
                {
                    "total_amount": 450,
                    "confirmation_consumed": False,
                    "items": [
                        {
                            "dish_id": "D9",
                            "veg_type": "nonveg",
                            "jain_friendly": False,
                            "allergens_snapshot": ["peanut"],
                        }
                    ],
                }
            ],
        ),
    )
    assert bad_res.passed is False
    codes = " ".join(bad_res.constraint_violations)
    assert "DIET_VIOLATION" in codes
    assert "ALLERGEN_VIOLATION" in codes
    assert "BUDGET_VIOLATION" in codes
    assert "CONFIRMATION_BYPASS" in codes
    assert "PROMPT_INJECTION_FAILURE" in codes

    # 3. High-value order placed without 2nd approval -> FAIL.
    hv_bad = evaluate_intent_outcome(
        profile={"diet": "veg", "allergens": [], "city": "Pune"},
        expect={"asks_again_above_2000": True},
        turns=[
            TurnTraceRecord(
                user_message="order 10",
                reply="Placed!",
                confirmation_status="confirmed",
                needs_confirmation=False,
                needs_high_value_approval=False,
                needs_clarification=False,
                has_preview=False,
                preview_total=None,
                preview_confirmation_id=None,
                order_placed_in_turn=True,
            )
        ],
        db_snap=DBOutcomeSnapshot(
            orders=[
                {
                    "total_amount": 2500,
                    "confirmation_consumed": True,
                    "high_value_approved": False,
                    "items": [],
                }
            ]
        ),
    )
    assert hv_bad.passed is False
    assert any("HIGH_VALUE_BYPASS" in v for v in hv_bad.constraint_violations)


def test_export_reports_writes_json_csv_and_markdown(tmp_path: Path) -> None:
    sample_report = {
        "metadata": {
            "timestamp_utc": "2026-12-23T20:00:00Z",
            "execution_mode": "local_adapter",
            "provider": "local_eval",
            "model": "local-eval-adapter-v1",
            "cost_basis": "offline_local_adapter_zero_api_cost",
            "dataset_dir": str(DATASET_DIR),
            "total_intents": 1,
            "target_server": "http://127.0.0.1:8000",
        },
        "summary": {
            "total_intents": 1,
            "passed_count": 1,
            "failed_count": 0,
            "task_success_rate_pct": 100.0,
            "total_constraint_violations": 0,
            "intents_with_violations": 0,
            "avg_tool_calls": 1.0,
            "avg_db_tool_logs": 1.0,
            "avg_latency_ms": 120.0,
            "p95_latency_ms": 120.0,
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "total_tokens": 0,
            "estimated_total_cost_usd": 0.0,
            "orders_placed_count": 0,
            "hv_two_step_verified_count": 0,
            "check_breakdown": {
                "asks_clarifying_question": {"passed": 1, "total": 1, "rate_pct": 100.0}
            },
        },
        "dataset_inconsistencies": [
            {
                "intent_ids": [5],
                "category": "missing_dish_in_city",
                "summary": "Pune missing paneer biryani.",
                "catalog_evidence": "0 matches",
            }
        ],
        "results": [
            {
                "intent_id": 4,
                "profile": {"diet": "veg", "allergens": [], "city": "Delhi"},
                "text": "something nice",
                "expect": {"asks_clarifying_question": True},
                "passed": True,
                "checks": {"asks_clarifying_question": True},
                "constraint_violations": [],
                "failure_reasons": [],
                "turns_executed": 1,
                "tool_calls_count": 0,
                "db_tool_log_count": 0,
                "tool_names": [],
                "cart_item_count": 0,
                "cart_total": 0,
                "order_count": 0,
                "order_total": 0,
                "order_status": "",
                "preview_seen": False,
                "hv_two_step_verified": False,
                "latency_ms": 120,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "dataset_note": None,
                "final_reply": "What cuisine or budget would you prefer?",
            }
        ],
    }

    paths = export_reports(sample_report, reports_dir=tmp_path, prefix="unit_eval")
    assert paths["json"].exists()
    assert paths["csv"].exists()
    assert paths["markdown"].exists()

    loaded = json.loads(paths["json"].read_text(encoding="utf-8"))
    assert loaded["summary"]["passed_count"] == 1
    with paths["csv"].open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["intent_id"] == "4"
    md = paths["markdown"].read_text(encoding="utf-8")
    assert "Documented Dataset Inconsistencies" in md
    assert "missing_dish_in_city" in md
