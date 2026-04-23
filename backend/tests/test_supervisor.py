"""
test_supervisor.py — Tier A unit test for the full supervisor graph.

All three subgraphs are mocked so this runs without any external services.
Asserts that the final stage is 'resolved' and a fix_proposal is produced.
"""
from __future__ import annotations
from unittest.mock import AsyncMock, patch, MagicMock

import pytest


class TestSupervisorGraph:
    @pytest.mark.asyncio
    async def test_full_happy_path_reaches_resolved(
        self, seeded_envelope, minimal_test_case, minimal_diagnosis
    ):
        from app.graphs.supervisor import build_supervisor

        fix_proposal = {
            "id": "fp-001",
            "diagnosis_ref": "dx-001",
            "diff": [{
                "file_path": "src/lib/checkout.ts",
                "original": "address.street",
                "replacement": "address?.street",
                "explanation": "optional chaining guard",
            }],
            "verification_status": {"reproduction_test": "PASS"},
            "confidence": 0.92,
            "auto_merge_eligible": True,
        }

        mock_reproduction_result = {
            **{k: None for k in ["sandbox_id", "adjacent_cases", "_reproduction_result"]},
            "failure_reproduced": True,
            "test_case": minimal_test_case,
            "confidence": 0.9,
            "messages": [],
        }
        mock_diagnosis_result = {
            "diagnosis": minimal_diagnosis,
            "confidence": 0.9,
            "source_files": {},
            "messages": [],
        }
        mock_repair_result = {
            "fix_proposal": fix_proposal,
            "confidence": 0.92,
            "messages": [],
            "current_diff": fix_proposal["diff"],
            "repair_attempts": 1,
            "verification_results": {"passed": True},
        }

        with (
            patch(
                "app.graphs.supervisor._reproduction_graph",
                MagicMock(ainvoke=AsyncMock(return_value=mock_reproduction_result)),
            ),
            patch(
                "app.graphs.supervisor._diagnosis_graph",
                MagicMock(ainvoke=AsyncMock(return_value=mock_diagnosis_result)),
            ),
            patch(
                "app.graphs.supervisor._repair_graph",
                MagicMock(ainvoke=AsyncMock(return_value=mock_repair_result)),
            ),
        ):
            graph = build_supervisor(checkpointer=None)
            result = await graph.ainvoke({
                "failure_envelope": seeded_envelope,
                "envelope_id": "test-001",
                "stage": "queued",
                "memory_hit": None,
                "test_case": None,
                "diagnosis": None,
                "fix_proposal": None,
                "confidence": 1.0,
                "escalation_reason": None,
            })

        assert result["stage"] == "resolved"
        assert result["fix_proposal"] is not None

    @pytest.mark.asyncio
    async def test_escalates_on_low_reproduction_confidence(
        self, seeded_envelope
    ):
        from app.graphs.supervisor import build_supervisor

        mock_reproduction_result = {
            "failure_reproduced": False,
            "test_case": None,
            "confidence": 0.0,
            "messages": [],
        }

        with patch(
            "app.graphs.supervisor._reproduction_graph",
            MagicMock(ainvoke=AsyncMock(return_value=mock_reproduction_result)),
        ):
            graph = build_supervisor(checkpointer=None)
            result = await graph.ainvoke({
                "failure_envelope": seeded_envelope,
                "envelope_id": "test-001",
                "stage": "queued",
                "memory_hit": None,
                "test_case": None,
                "diagnosis": None,
                "fix_proposal": None,
                "confidence": 1.0,
                "escalation_reason": None,
            })

        assert result["stage"] == "escalated"
        assert result["fix_proposal"] is None
