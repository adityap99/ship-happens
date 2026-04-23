"""
conftest.py — shared pytest fixtures.

Tier A (unit): mock LLM + mock Playwright — no external dependencies.
Tier B (subgraph integration): mock LLM, real Playwright against local app.
Tier C (end-to-end): real LLM + real Playwright — CI only with secrets.
"""
from __future__ import annotations
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage


# ── FailureEnvelope fixtures ───────────────────────────────────────────────

@pytest.fixture()
def seeded_envelope() -> dict:
    """The canonical Phase 0 seeded TypeError envelope."""
    return {
        "id": "test-001",
        "timestamp": "2025-01-01T00:00:00Z",
        "url": "http://localhost:3000/checkout",
        "userAgent": "pytest",
        "error": {
            "message": "TypeError: Cannot read properties of undefined (reading 'street')",
            "name": "TypeError",
            "stackTrace": (
                "TypeError: Cannot read properties of undefined (reading 'street')\n"
                "    at processOrder (src/lib/checkout.ts:8:20)\n"
                "    at handlePlaceOrder (src/components/CheckoutStepper.tsx:74:5)"
            ),
        },
        "interactionSequence": [
            {"type": "navigate", "url": "http://localhost:3000/checkout", "timestamp": 0},
            {"type": "click", "selector": "[data-testid='continue-to-shipping']", "timestamp": 800},
            {"type": "click", "selector": "[data-testid='skip-address']", "timestamp": 1600},
            {"type": "click", "selector": "[data-testid='place-order']", "timestamp": 2400},
        ],
        "networkLog": [],
        "sessionId": "test-session",
        "userId": "test-user",
    }


@pytest.fixture()
def minimal_test_case() -> dict:
    return {
        "id": "tc-001",
        "envelope_ref": "test-001",
        "playwright_script": "// mock script",
        "network_fixtures": [],
        "failure_assertion": "TypeError: Cannot read properties of undefined (reading 'street')",
        "reproduced": True,
        "confidence": 0.9,
        "screenshot": "",
        "playwright_trace": "",
        "adjacent_cases": [],
    }


@pytest.fixture()
def minimal_diagnosis() -> dict:
    return {
        "id": "dx-001",
        "test_case_ref": "tc-001",
        "affected_component": {
            "file_path": "src/lib/checkout.ts",
            "function_name": "processOrder",
            "line_number": 8,
            "code_snippet": "const order = { street: address.street };",
        },
        "failure_condition": "user.address is undefined when user skips the address step",
        "root_cause": {
            "classification": "NULL_REFERENCE",
            "explanation": (
                "processOrder receives undefined when user.address has not been set, "
                "then immediately accesses .street without a null guard."
            ),
            "confidence": 0.9,
            "evidence_chain": [
                {"signal": "stack_trace", "observation": "crash at checkout.ts:8"},
                {"signal": "code", "observation": "no null check before address.street access"},
            ],
        },
        "adjacent_risks": [],
        "repair_constraints": ["do not change the function signature of processOrder"],
    }


# ── Mock LLM factory ───────────────────────────────────────────────────────

def make_mock_llm(response_content: str):
    """Return a mock ChatAnthropic that always replies with response_content."""
    mock_llm = AsyncMock()
    mock_llm.ainvoke = AsyncMock(return_value=AIMessage(content=response_content))
    return mock_llm


@pytest.fixture()
def mock_diagnosis_llm():
    """LLM that returns a valid DiagnosisDocument JSON."""
    diagnosis_json = json.dumps({
        "affected_component": {
            "file_path": "src/lib/checkout.ts",
            "function_name": "processOrder",
            "line_number": 8,
            "code_snippet": "const order = { street: address.street };",
        },
        "failure_condition": "user.address is undefined",
        "root_cause": {
            "classification": "NULL_REFERENCE",
            "explanation": "Missing null guard before address access.",
            "confidence": 0.9,
            "evidence_chain": [],
        },
        "adjacent_risks": [],
        "repair_constraints": [],
    })
    return make_mock_llm(diagnosis_json)


@pytest.fixture()
def mock_repair_llm():
    """LLM that returns a valid fix JSON."""
    fix_json = json.dumps({
        "file_path": "src/lib/checkout.ts",
        "original": "export function processOrder(address: OrderAddress)",
        "replacement": (
            "export function processOrder(address: OrderAddress | undefined)"
        ),
        "explanation": "Add undefined guard to processOrder parameter type.",
        "confidence": 0.9,
    })
    return make_mock_llm(fix_json)


# ── Mock Playwright runner ─────────────────────────────────────────────────

@pytest.fixture()
def mock_playwright_reproduced():
    """Playwright runner that reports the error was reproduced."""
    return {
        "reproduced": True,
        "error_message": "TypeError: Cannot read properties of undefined (reading 'street')",
        "screenshot": "",
        "trace_path": "/tmp/sh-traces/test.zip",
        "playwright_script": "// generated script",
    }


@pytest.fixture()
def mock_playwright_not_reproduced():
    return {
        "reproduced": False,
        "error_message": "",
        "screenshot": "",
        "trace_path": "",
        "playwright_script": "",
    }


@pytest.fixture()
def mock_test_case_pass():
    return {"passed": True, "error_message": "", "trace_path": ""}


@pytest.fixture()
def mock_test_case_fail():
    return {
        "passed": False,
        "error_message": "TypeError still occurs",
        "trace_path": "",
    }
