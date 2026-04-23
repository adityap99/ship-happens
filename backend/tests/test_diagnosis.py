"""
test_diagnosis.py — Tier A unit tests for the diagnosis subgraph.
"""
from __future__ import annotations
import json
from unittest.mock import AsyncMock, patch, MagicMock

import pytest
from langchain_core.messages import AIMessage

from app.graphs.diagnosis import build_diagnosis_graph


VALID_DIAGNOSIS_JSON = json.dumps({
    "affected_component": {
        "file_path": "src/lib/checkout.ts",
        "function_name": "processOrder",
        "line_number": 8,
        "code_snippet": "const order = { street: address.street };",
    },
    "failure_condition": "user.address is undefined when skipping address step",
    "root_cause": {
        "classification": "NULL_REFERENCE",
        "explanation": "processOrder accesses address.street without checking for undefined.",
        "confidence": 0.92,
        "evidence_chain": [
            {"signal": "stack_trace", "observation": "crash at checkout.ts:8"},
            {"signal": "code", "observation": "no null check"},
        ],
    },
    "adjacent_risks": [],
    "repair_constraints": ["do not change function signature"],
})


class TestDiagnosisGraph:
    @pytest.fixture()
    def graph(self):
        return build_diagnosis_graph()

    @pytest.mark.asyncio
    async def test_produces_null_reference_classification(
        self, graph, seeded_envelope, minimal_test_case
    ):
        mock_agent_result = {"messages": [AIMessage(content=VALID_DIAGNOSIS_JSON)]}

        with (
            patch("app.graphs.diagnosis.read_source_file", return_value="// source"),
            patch(
                "app.graphs.diagnosis.create_react_agent",
                return_value=MagicMock(ainvoke=AsyncMock(return_value=mock_agent_result)),
            ),
        ):
            result = await graph.ainvoke({
                "test_case": minimal_test_case,
                "failure_envelope": seeded_envelope,
                "source_files": {},
                "messages": [],
                "diagnosis": None,
                "confidence": 0.0,
            })

        assert result["diagnosis"]["root_cause"]["classification"] == "NULL_REFERENCE"
        assert result["confidence"] >= 0.9

    @pytest.mark.asyncio
    async def test_diagnosis_has_required_fields(
        self, graph, seeded_envelope, minimal_test_case
    ):
        mock_agent_result = {"messages": [AIMessage(content=VALID_DIAGNOSIS_JSON)]}

        with (
            patch("app.graphs.diagnosis.read_source_file", return_value="// source"),
            patch(
                "app.graphs.diagnosis.create_react_agent",
                return_value=MagicMock(ainvoke=AsyncMock(return_value=mock_agent_result)),
            ),
        ):
            result = await graph.ainvoke({
                "test_case": minimal_test_case,
                "failure_envelope": seeded_envelope,
                "source_files": {},
                "messages": [],
                "diagnosis": None,
                "confidence": 0.0,
            })

        diagnosis = result["diagnosis"]
        assert "id" in diagnosis
        assert "affected_component" in diagnosis
        assert "root_cause" in diagnosis
        assert "failure_condition" in diagnosis
