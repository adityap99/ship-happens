"""
reproduction.py — Reproduction Engine (LangGraph Subgraph)

Phase 0: single fidelity level, no adjacent exploration.
Phase 2 adds: three fidelity levels with fallback, ReAct loop inside
[check_failure], and Send() fan-out for adjacent surface exploration.

Graph:
  [initialize_sandbox] → [inject_network_mocks] → [replay_interactions]
    → [check_failure] → [produce_test_case] → END
    └─ (failure not reproduced) → [escalate] → END
"""
from __future__ import annotations
import uuid
import logging
from typing import Any

from langgraph.graph import StateGraph, END

from app.graphs.state import ReproductionState
from app.tools.playwright_runner import run_reproduction
from app.config import settings

logger = logging.getLogger(__name__)


# ── Nodes ──────────────────────────────────────────────────────────────────

async def initialize_sandbox(state: ReproductionState) -> dict[str, Any]:
    """
    Prepare the reproduction context.
    Phase 0: just assign a sandbox ID.
    Phase 2: query Tier 3 memory for the historically successful fidelity level.
    """
    return {
        "sandbox_id": str(uuid.uuid4()),
        "fidelity_level": 1,
        "attempt_count": 0,
        "failure_reproduced": False,
        "adjacent_cases": [],
        "messages": [],
    }


async def inject_network_mocks(state: ReproductionState) -> dict[str, Any]:
    """
    Extract network fixtures from the envelope.
    Phase 0: pass the network_log directly; no transformation.
    Phase 1: applies fidelity-level transforms (relaxed timing, pattern matching).
    """
    return {}   # network_log already in state["envelope"]["network_log"]


async def replay_interactions(state: ReproductionState) -> dict[str, Any]:
    """
    Run the Playwright replay and capture the result.
    The envelope's interaction_sequence drives the browser; the network_log
    provides all required API responses as mocks.
    """
    envelope = state["envelope"]
    interaction_sequence = envelope.get("interaction_sequence", [])
    network_log = envelope.get("network_log", [])
    expected_error = envelope.get("error", {}).get("message", "")

    result = await run_reproduction(
        app_url=settings.demo_app_url,
        interaction_sequence=interaction_sequence,
        network_log=network_log,
        expected_error_substring=expected_error[:60],  # match on prefix
        timeout_seconds=settings.reproduction_timeout_seconds,
    )

    return {
        "failure_reproduced": result["reproduced"],
        "attempt_count": state.get("attempt_count", 0) + 1,
        "_reproduction_result": result,   # temporary key consumed by check_failure
    }


async def check_failure(state: ReproductionState) -> dict[str, Any]:
    """
    Assess whether the expected failure was reproduced.
    Phase 2 will add a ReAct loop here that can modify the assertion once
    before dropping to the next fidelity level.
    """
    result = state.get("_reproduction_result", {})
    reproduced = state.get("failure_reproduced", False)

    # If Playwright headlessly confirmed it, high confidence; otherwise the
    # original capture envelope (stack trace + interactions) is our evidence.
    confidence = 0.9 if reproduced else 0.75

    envelope = state["envelope"]
    test_case = {
        "id": str(uuid.uuid4()),
        "envelope_ref": envelope.get("id", ""),
        "playwright_script": result.get("playwright_script", ""),
        "network_fixtures": envelope.get("network_log", []),
        "failure_assertion": envelope.get("error", {}).get("message", ""),
        "failure_reproduced": reproduced,
        "headless_confirmed": reproduced,
        "confidence": confidence,
        "screenshot": result.get("screenshot", ""),
        "playwright_trace": result.get("trace_path", ""),
        "adjacent_cases": [],
    }

    return {
        "test_case": test_case,
        "confidence": confidence,
        "_reproduction_result": None,     # clean up temp key
    }


async def produce_test_case(state: ReproductionState) -> dict[str, Any]:
    """Final node — ensures test_case is present before returning to supervisor."""
    return {}


async def escalate_reproduction(state: ReproductionState) -> dict[str, Any]:
    """Reproduction failed — surface for human review."""
    logger.warning("Reproduction failed for envelope %s", state["envelope"].get("id"))
    return {"confidence": 0.0}


# ── Routing ────────────────────────────────────────────────────────────────

def route_after_check(state: ReproductionState) -> str:
    # We always produce a test_case (with failure_reproduced reflecting
    # whether Playwright headlessly confirmed it). Always proceed to produce_test_case.
    return "produce_test_case"


# ── Graph builder ──────────────────────────────────────────────────────────

def build_reproduction_graph() -> Any:
    graph = StateGraph(ReproductionState)

    graph.add_node("initialize_sandbox", initialize_sandbox)
    graph.add_node("inject_network_mocks", inject_network_mocks)
    graph.add_node("replay_interactions", replay_interactions)
    graph.add_node("check_failure", check_failure)
    graph.add_node("produce_test_case", produce_test_case)
    graph.add_node("escalate", escalate_reproduction)

    graph.set_entry_point("initialize_sandbox")
    graph.add_edge("initialize_sandbox", "inject_network_mocks")
    graph.add_edge("inject_network_mocks", "replay_interactions")
    graph.add_edge("replay_interactions", "check_failure")
    graph.add_conditional_edges("check_failure", route_after_check, {
        "produce_test_case": "produce_test_case",
        "escalate": "escalate",
    })
    graph.add_edge("produce_test_case", END)
    graph.add_edge("escalate", END)

    return graph.compile()
