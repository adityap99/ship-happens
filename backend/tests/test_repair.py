"""
test_repair.py — Tier A unit tests for the repair subgraph.
"""
from __future__ import annotations
import json
from unittest.mock import AsyncMock, patch, MagicMock

import pytest
from langchain_core.messages import AIMessage

from app.graphs.repair import build_repair_graph

VALID_FIX_JSON = json.dumps({
    "file_path": "src/lib/checkout.ts",
    "original": "export function processOrder(address: OrderAddress) {",
    "replacement": (
        "export function processOrder(address: OrderAddress | undefined) {\n"
        "  if (!address) throw new Error('address is required');"
    ),
    "explanation": "Add undefined guard to processOrder.",
    "confidence": 0.92,
})


def _make_fake_source():
    return (
        "import type { OrderAddress } from '../types';\n\n"
        "export function processOrder(address: OrderAddress) {\n"
        "  const order = { street: address.street };\n"
        "  return order;\n"
        "}\n"
    )


class TestRepairGraph:
    @pytest.fixture()
    def graph(self):
        return build_repair_graph()

    @pytest.mark.asyncio
    async def test_produces_fix_proposal_on_first_pass(
        self, graph, minimal_diagnosis, mock_test_case_pass
    ):
        source = _make_fake_source()

        with (
            patch("app.graphs.repair.read_source_file", return_value=source),
            patch("app.graphs.repair.write_source_file"),
            patch(
                "app.graphs.repair.run_test_case",
                new_callable=AsyncMock,
                return_value=mock_test_case_pass,
            ),
            patch(
                "langchain_anthropic.ChatAnthropic.ainvoke",
                new_callable=AsyncMock,
                return_value=AIMessage(content=VALID_FIX_JSON),
            ),
        ):
            result = await graph.ainvoke({
                "diagnosis": minimal_diagnosis,
                "source_files": {"__playwright_script__": "// script"},
                "repair_brief": "",
                "memory_context": None,
                "current_diff": None,
                "repair_attempts": 0,
                "verification_results": None,
                "fix_proposal": None,
                "messages": [],
                "confidence": 0.0,
            })

        assert result["fix_proposal"] is not None
        assert result["fix_proposal"]["verification_status"]["reproduction_test"] == "PASS"

    @pytest.mark.asyncio
    async def test_escalates_after_max_attempts(
        self, graph, minimal_diagnosis, mock_test_case_fail
    ):
        source = _make_fake_source()

        with (
            patch("app.graphs.repair.read_source_file", return_value=source),
            patch("app.graphs.repair.write_source_file"),
            patch(
                "app.graphs.repair.run_test_case",
                new_callable=AsyncMock,
                return_value=mock_test_case_fail,
            ),
            patch("app.config.settings.max_repair_attempts", 2),
            patch(
                "langchain_anthropic.ChatAnthropic.ainvoke",
                new_callable=AsyncMock,
                return_value=AIMessage(content=VALID_FIX_JSON),
            ),
        ):
            result = await graph.ainvoke({
                "diagnosis": minimal_diagnosis,
                "source_files": {"__playwright_script__": "// script"},
                "repair_brief": "",
                "memory_context": None,
                "current_diff": None,
                "repair_attempts": 0,
                "verification_results": None,
                "fix_proposal": None,
                "messages": [],
                "confidence": 0.0,
            })

        assert result["fix_proposal"] is None
        assert result["confidence"] == 0.0
