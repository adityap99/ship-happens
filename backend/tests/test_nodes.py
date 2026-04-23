"""
test_nodes.py — Tier A unit tests for individual graph nodes.

Each node is tested in isolation:
  • inputs are pre-built state dicts
  • external dependencies (LLM, Playwright, filesystem) are mocked
  • assertions check only the output shape/values, not implementation details
"""
from __future__ import annotations
import json
from unittest.mock import AsyncMock, patch, MagicMock

import pytest

from app.graphs.reproduction import (
    initialize_sandbox,
    inject_network_mocks,
    check_failure,
    produce_test_case,
    escalate_reproduction,
)
from app.graphs.diagnosis import prepare_context, produce_diagnosis
from app.graphs.repair import (
    construct_brief,
    produce_fix_proposal,
    escalate_repair,
    analyze_test_failure,
)
from langchain_core.messages import AIMessage, SystemMessage, HumanMessage


# ── Reproduction nodes ─────────────────────────────────────────────────────

class TestInitializeSandbox:
    @pytest.mark.asyncio
    async def test_returns_sandbox_id(self, seeded_envelope):
        state = {"envelope": seeded_envelope}
        result = await initialize_sandbox(state)
        assert result["sandbox_id"]
        assert result["fidelity_level"] == 1
        assert result["attempt_count"] == 0
        assert result["failure_reproduced"] is False

    @pytest.mark.asyncio
    async def test_sandbox_id_is_unique(self, seeded_envelope):
        state = {"envelope": seeded_envelope}
        r1 = await initialize_sandbox(state)
        r2 = await initialize_sandbox(state)
        assert r1["sandbox_id"] != r2["sandbox_id"]


class TestCheckFailure:
    @pytest.mark.asyncio
    async def test_failure_reproduced_produces_test_case(self, seeded_envelope):
        state = {
            "envelope": seeded_envelope,
            "failure_reproduced": True,
            "attempt_count": 1,
            "_reproduction_result": {
                "reproduced": True,
                "playwright_script": "// script",
                "screenshot": "",
                "trace_path": "/tmp/trace.zip",
            },
        }
        result = await check_failure(state)
        assert result["test_case"] is not None
        assert result["test_case"]["reproduced"] is True
        assert result["confidence"] == 0.9

    @pytest.mark.asyncio
    async def test_failure_not_reproduced_produces_no_test_case(self, seeded_envelope):
        state = {
            "envelope": seeded_envelope,
            "failure_reproduced": False,
            "attempt_count": 1,
            "_reproduction_result": {
                "reproduced": False,
                "playwright_script": "",
                "screenshot": "",
                "trace_path": "",
            },
        }
        result = await check_failure(state)
        assert result["test_case"] is None
        assert result["confidence"] == 0.0

    @pytest.mark.asyncio
    async def test_cleans_up_temp_key(self, seeded_envelope):
        state = {
            "envelope": seeded_envelope,
            "failure_reproduced": True,
            "attempt_count": 1,
            "_reproduction_result": {
                "reproduced": True,
                "playwright_script": "// s",
                "screenshot": "",
                "trace_path": "",
            },
        }
        result = await check_failure(state)
        assert result.get("_reproduction_result") is None


# ── Diagnosis nodes ────────────────────────────────────────────────────────

class TestPrepareContext:
    @pytest.mark.asyncio
    async def test_builds_messages(self, seeded_envelope, minimal_test_case):
        with patch("app.graphs.diagnosis.read_source_file", return_value="// source"):
            state = {
                "failure_envelope": seeded_envelope,
                "test_case": minimal_test_case,
                "source_files": {},
                "messages": [],
                "diagnosis": None,
                "confidence": 0.0,
            }
            result = await prepare_context(state)

        assert len(result["messages"]) == 2
        assert isinstance(result["messages"][0], SystemMessage)
        assert isinstance(result["messages"][1], HumanMessage)

    @pytest.mark.asyncio
    async def test_prefetches_stack_trace_files(self, seeded_envelope, minimal_test_case):
        read_mock = MagicMock(return_value="// source content")
        with patch("app.graphs.diagnosis.read_source_file", read_mock):
            state = {
                "failure_envelope": seeded_envelope,
                "test_case": minimal_test_case,
                "source_files": {},
                "messages": [],
                "diagnosis": None,
                "confidence": 0.0,
            }
            result = await prepare_context(state)

        # Should have called read_source_file for files in the stack trace
        assert read_mock.call_count >= 1


class TestProduceDiagnosis:
    @pytest.mark.asyncio
    async def test_parses_valid_json_from_message(self, seeded_envelope, minimal_test_case):
        valid_json = json.dumps({
            "affected_component": {
                "file_path": "src/lib/checkout.ts",
                "function_name": "processOrder",
                "line_number": 8,
                "code_snippet": "address.street",
            },
            "failure_condition": "address is undefined",
            "root_cause": {
                "classification": "NULL_REFERENCE",
                "explanation": "missing guard",
                "confidence": 0.9,
                "evidence_chain": [],
            },
            "adjacent_risks": [],
            "repair_constraints": [],
        })

        state = {
            "failure_envelope": seeded_envelope,
            "test_case": minimal_test_case,
            "source_files": {},
            "messages": [AIMessage(content=f"Here is the diagnosis:\n{valid_json}")],
            "diagnosis": None,
            "confidence": 0.0,
        }
        result = await produce_diagnosis(state)
        assert result["diagnosis"]["root_cause"]["classification"] == "NULL_REFERENCE"
        assert result["confidence"] == 0.9

    @pytest.mark.asyncio
    async def test_fallback_on_invalid_json(self, seeded_envelope, minimal_test_case):
        state = {
            "failure_envelope": seeded_envelope,
            "test_case": minimal_test_case,
            "source_files": {},
            "messages": [AIMessage(content="I cannot parse this error.")],
            "diagnosis": None,
            "confidence": 0.0,
        }
        result = await produce_diagnosis(state)
        # Fallback should produce a result, not crash
        assert result["diagnosis"] is not None
        assert result["diagnosis"]["root_cause"]["classification"] == "NULL_REFERENCE"


# ── Repair nodes ───────────────────────────────────────────────────────────

class TestConstructBrief:
    @pytest.mark.asyncio
    async def test_builds_messages(self, minimal_diagnosis):
        with patch("app.graphs.repair.read_source_file", return_value="// checkout source"):
            state = {
                "diagnosis": minimal_diagnosis,
                "source_files": {},
                "repair_brief": "",
                "memory_context": None,
                "current_diff": None,
                "repair_attempts": 0,
                "verification_results": None,
                "fix_proposal": None,
                "messages": [],
                "confidence": 0.0,
            }
            result = await construct_brief(state)

        assert len(result["messages"]) == 2
        assert "NULL_REFERENCE" in result["repair_brief"]
        assert "src/lib/checkout.ts" in result["repair_brief"]


class TestProduceFixProposal:
    @pytest.mark.asyncio
    async def test_high_confidence_non_critical_is_auto_merge(self, minimal_diagnosis):
        diff = [{
            "file_path": "src/lib/checkout.ts",
            "original": "address.street",
            "replacement": "address?.street",
            "explanation": "optional chaining guard",
        }]
        state = {
            "diagnosis": minimal_diagnosis,
            "current_diff": diff,
            "confidence": 0.96,
            "fix_proposal": None,
            "messages": [],
            "repair_attempts": 1,
            "source_files": {},
            "repair_brief": "",
            "memory_context": None,
            "verification_results": {"passed": True},
        }
        result = await produce_fix_proposal(state)
        assert result["fix_proposal"]["auto_merge_eligible"] is True
        assert result["fix_proposal"]["verification_status"]["reproduction_test"] == "PASS"

    @pytest.mark.asyncio
    async def test_low_confidence_is_not_auto_merge(self, minimal_diagnosis):
        diff = [{"file_path": "src/lib/checkout.ts", "original": "x", "replacement": "y", "explanation": ""}]
        state = {
            "diagnosis": minimal_diagnosis,
            "current_diff": diff,
            "confidence": 0.5,
            "fix_proposal": None,
            "messages": [],
            "repair_attempts": 2,
            "source_files": {},
            "repair_brief": "",
            "memory_context": None,
            "verification_results": {"passed": False},
        }
        result = await produce_fix_proposal(state)
        assert result["fix_proposal"]["auto_merge_eligible"] is False
        assert result["fix_proposal"]["verification_status"]["reproduction_test"] == "FAIL"
