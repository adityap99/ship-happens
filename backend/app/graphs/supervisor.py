"""
supervisor.py — LangGraph Supervisor Graph

Orchestrates the three subgraphs: Reproduction → Diagnosis → Repair.
Uses LangGraph's Postgres checkpointer for durable state across process restarts.

Graph:
  [ingest] → [reproduce] → [diagnose] → [repair] → [integrate] → END
      Each edge has a confidence gate: low confidence → [escalate] → END
"""
from __future__ import annotations
import logging
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import StateGraph, END

from app.graphs.state import WorkflowState, ReproductionState, DiagnosisState, RepairState
from app.graphs.reproduction import build_reproduction_graph
from app.graphs.diagnosis import build_diagnosis_graph
from app.graphs.repair import build_repair_graph

logger = logging.getLogger(__name__)

CONFIDENCE_THRESHOLD = 0.6   # below this at any stage → escalate


# ── Subgraph instances (built once, reused) ────────────────────────────────
_reproduction_graph = build_reproduction_graph()
_diagnosis_graph = build_diagnosis_graph()
_repair_graph = build_repair_graph()


# ── Nodes ──────────────────────────────────────────────────────────────────

async def ingest_node(state: WorkflowState) -> dict[str, Any]:
    """
    Load the FailureEnvelope and query Tier 3 memory for a fingerprint match.
    Phase 5 activates the memory query; Phase 0 always returns memory_hit=None.
    """
    return {
        "stage": "reproducing",
        "memory_hit": None,   # Phase 5: query pgvector here
        "confidence": 1.0,
    }


async def reproduce_node(state: WorkflowState) -> dict[str, Any]:
    """Bridge WorkflowState → ReproductionState, run subgraph, extract results."""
    subgraph_input: ReproductionState = {
        "envelope": state["failure_envelope"],
        "sandbox_id": "",
        "fidelity_level": 1,
        "attempt_count": 0,
        "failure_reproduced": False,
        "test_case": None,
        "adjacent_cases": [],
        "confidence": 0.0,
        "messages": [],
    }

    result = await _reproduction_graph.ainvoke(subgraph_input)

    return {
        "test_case": result.get("test_case"),
        "confidence": result.get("confidence", 0.0),
        "stage": "diagnosing",
    }


async def diagnose_node(state: WorkflowState) -> dict[str, Any]:
    """Bridge WorkflowState → DiagnosisState, run subgraph, extract results."""
    test_case = state.get("test_case") or {}
    subgraph_input: DiagnosisState = {
        "test_case": test_case,
        "failure_envelope": state["failure_envelope"],
        "source_files": {},
        "messages": [],
        "diagnosis": None,
        "confidence": 0.0,
    }

    result = await _diagnosis_graph.ainvoke(subgraph_input)

    return {
        "diagnosis": result.get("diagnosis"),
        "confidence": result.get("confidence", 0.0),
        "stage": "repairing",
    }


async def repair_node(state: WorkflowState) -> dict[str, Any]:
    """Bridge WorkflowState → RepairState, run subgraph, extract results."""
    diagnosis = state.get("diagnosis") or {}
    test_case = state.get("test_case") or {}

    # Stash the playwright script in source_files so the repair subgraph
    # can pass it to run_reproduction_test without changing the state contract.
    source_files: dict[str, str] = {}
    if test_case.get("playwright_script"):
        source_files["__playwright_script__"] = test_case["playwright_script"]

    subgraph_input: RepairState = {
        "diagnosis": diagnosis,
        "source_files": source_files,
        "repair_brief": "",
        "memory_context": None,   # Phase 5: inject historical fix patterns here
        "current_diff": None,
        "repair_attempts": 0,
        "verification_results": None,
        "fix_proposal": None,
        "messages": [],
        "confidence": 0.0,
    }

    result = await _repair_graph.ainvoke(subgraph_input)

    return {
        "fix_proposal": result.get("fix_proposal"),
        "confidence": result.get("confidence", 0.0),
        "stage": "resolved" if result.get("fix_proposal") else "escalated",
    }


async def integrate_node(state: WorkflowState) -> dict[str, Any]:
    """
    Finalise the resolved workflow:
      1. Write MemoryEntry to Tier 3 store (Phase 5).
      2. Promote TestCase to permanent test suite (Phase 5).
      3. Create PR / trigger auto-merge (Phase 4).
      4. Send notifications (Phase 6).

    Phase 0: log the fix proposal and mark as resolved.
    """
    fix = state.get("fix_proposal") or {}
    logger.info(
        "Workflow resolved. Fix confidence=%.2f auto_merge=%s diff_hunks=%d",
        fix.get("confidence", 0),
        fix.get("auto_merge_eligible", False),
        len(fix.get("diff", [])),
    )

    if fix.get("diff"):
        for hunk in fix["diff"]:
            logger.info(
                "  DIFF %s\n  --- %s\n  +++ %s",
                hunk.get("file_path"),
                hunk.get("original", "")[:80],
                hunk.get("replacement", "")[:80],
            )

    return {"stage": "resolved"}


async def escalate_node(state: WorkflowState) -> dict[str, Any]:
    """
    Surface to human review via LangGraph interrupt().
    Phase 0: log the escalation with full context and stop.
    Phase 6: sends a Slack notification with the full context package.
    """
    reason = state.get("escalation_reason") or "confidence below threshold"
    logger.warning(
        "ESCALATED at stage=%s reason=%s envelope=%s",
        state.get("stage"),
        reason,
        state.get("envelope_id"),
    )
    return {"stage": "escalated", "escalation_reason": reason}


# ── Routing ────────────────────────────────────────────────────────────────

def route_after_ingest(state: WorkflowState) -> str:
    if state.get("memory_hit"):
        return "repair"     # Phase 5: fast-path skip to repair
    return "reproduce"


def route_after_reproduce(state: WorkflowState) -> str:
    if (state.get("confidence") or 0) < CONFIDENCE_THRESHOLD:
        return "escalate"
    return "diagnose"


def route_after_diagnose(state: WorkflowState) -> str:
    if (state.get("confidence") or 0) < CONFIDENCE_THRESHOLD:
        return "escalate"
    return "repair"


def route_after_repair(state: WorkflowState) -> str:
    if (state.get("confidence") or 0) < CONFIDENCE_THRESHOLD:
        return "escalate"
    return "integrate"


# ── Graph builder ──────────────────────────────────────────────────────────

def build_supervisor(checkpointer: Any | None = None) -> Any:
    graph = StateGraph(WorkflowState)

    graph.add_node("ingest", ingest_node)
    graph.add_node("reproduce", reproduce_node)
    graph.add_node("diagnose", diagnose_node)
    graph.add_node("repair", repair_node)
    graph.add_node("integrate", integrate_node)
    graph.add_node("escalate", escalate_node)

    graph.set_entry_point("ingest")
    graph.add_conditional_edges("ingest", route_after_ingest, {
        "reproduce": "reproduce",
        "repair": "repair",    # memory fast-path (Phase 5)
    })
    graph.add_conditional_edges("reproduce", route_after_reproduce, {
        "diagnose": "diagnose",
        "escalate": "escalate",
    })
    graph.add_conditional_edges("diagnose", route_after_diagnose, {
        "repair": "repair",
        "escalate": "escalate",
    })
    graph.add_conditional_edges("repair", route_after_repair, {
        "integrate": "integrate",
        "escalate": "escalate",
    })
    graph.add_edge("integrate", END)
    graph.add_edge("escalate", END)

    return graph.compile(checkpointer=checkpointer)
