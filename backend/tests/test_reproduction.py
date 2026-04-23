"""
test_reproduction.py — Tier A unit tests for the reproduction subgraph.

Tests the full graph with Playwright mocked out.
"""
from __future__ import annotations
from unittest.mock import AsyncMock, patch

import pytest

from app.graphs.reproduction import build_reproduction_graph


class TestReproductionGraph:
    @pytest.fixture()
    def graph(self):
        return build_reproduction_graph()

    @pytest.mark.asyncio
    async def test_successful_reproduction_produces_test_case(
        self, graph, seeded_envelope, mock_playwright_reproduced
    ):
        with patch(
            "app.graphs.reproduction.run_reproduction",
            new_callable=AsyncMock,
            return_value=mock_playwright_reproduced,
        ):
            result = await graph.ainvoke({
                "envelope": seeded_envelope,
                "sandbox_id": "",
                "fidelity_level": 1,
                "attempt_count": 0,
                "failure_reproduced": False,
                "test_case": None,
                "adjacent_cases": [],
                "confidence": 0.0,
                "messages": [],
            })

        assert result["failure_reproduced"] is True
        assert result["test_case"] is not None
        assert result["test_case"]["reproduced"] is True
        assert result["confidence"] == 0.9

    @pytest.mark.asyncio
    async def test_failed_reproduction_produces_no_test_case(
        self, graph, seeded_envelope, mock_playwright_not_reproduced
    ):
        with patch(
            "app.graphs.reproduction.run_reproduction",
            new_callable=AsyncMock,
            return_value=mock_playwright_not_reproduced,
        ):
            result = await graph.ainvoke({
                "envelope": seeded_envelope,
                "sandbox_id": "",
                "fidelity_level": 1,
                "attempt_count": 0,
                "failure_reproduced": False,
                "test_case": None,
                "adjacent_cases": [],
                "confidence": 0.0,
                "messages": [],
            })

        assert result["failure_reproduced"] is False
        assert result["test_case"] is None
        assert result["confidence"] == 0.0
