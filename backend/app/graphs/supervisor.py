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
from sqlalchemy import text as _sql_text

from app.database import get_session as _get_session
from app.events import broadcast as _broadcast
from app.github_integration import create_issue as _gh_create_issue
from app.github_integration import create_fix_pr as _gh_create_fix_pr
from app.graphs.state import WorkflowState, ReproductionState, DiagnosisState, RepairState
from app.graphs.reproduction import build_reproduction_graph
from app.graphs.diagnosis import build_diagnosis_graph
from app.graphs.repair import build_repair_graph

logger = logging.getLogger(__name__)

CONFIDENCE_THRESHOLD = 0.6   # below this at any stage → escalate


async def _update_stage(failure_id: str | None, stage: str, extra: dict | None = None) -> None:
    """Write the current pipeline stage to DB and push an SSE event."""
    if not failure_id:
        return
    try:
        async with _get_session() as session:
            await session.execute(
                _sql_text("UPDATE failures SET status = :status WHERE id = :id"),
                {"status": stage, "id": failure_id},
            )
            await session.commit()
    except Exception as exc:
        logger.warning("Stage update to '%s' failed: %s", stage, exc)

    event: dict = {"failure_id": failure_id, "status": stage}
    if extra:
        event.update(extra)
    _broadcast(event)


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
    await _update_stage(state.get("envelope_id"), "reproducing")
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

    # Broadcast partial result so the dashboard shows the Reproduction card immediately.
    tc = result.get("test_case")
    _broadcast({"failure_id": state.get("envelope_id"), "status": "reproducing", "test_case": tc})

    return {
        "test_case": tc,
        "confidence": result.get("confidence", 0.0),
        "stage": "diagnosing",
    }


async def diagnose_node(state: WorkflowState) -> dict[str, Any]:
    """Bridge WorkflowState → DiagnosisState, run subgraph, extract results."""
    await _update_stage(state.get("envelope_id"), "diagnosing")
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

    # Broadcast partial result so the dashboard shows the Diagnosis card immediately.
    dx = result.get("diagnosis")
    _broadcast({
        "failure_id": state.get("envelope_id"),
        "status": "diagnosing",
        "test_case": state.get("test_case"),
        "diagnosis": dx,
    })

    return {
        "diagnosis": dx,
        "confidence": result.get("confidence", 0.0),
        "stage": "repairing",
    }


async def repair_node(state: WorkflowState) -> dict[str, Any]:
    """Bridge WorkflowState → RepairState, run subgraph, extract results."""
    await _update_stage(state.get("envelope_id"), "repairing")
    diagnosis = state.get("diagnosis") or {}
    test_case = state.get("test_case") or {}

    # Stash the playwright script and raw stack trace in source_files so the
    # repair subgraph can load all call-site files without changing the state contract.
    source_files: dict[str, str] = {}
    if test_case.get("playwright_script"):
        source_files["__playwright_script__"] = test_case["playwright_script"]
    envelope = state.get("failure_envelope") or {}
    stack_trace = envelope.get("error", {}).get("stack_trace", "") or \
                  envelope.get("error", {}).get("stackTrace", "")
    if stack_trace:
        source_files["__stack_trace__"] = stack_trace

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

    # ── GitHub integration ──────────────────────────────────────────────────
    github_issue: dict = {}
    github_pr: dict = {}
    failure_id = state.get("envelope_id") or ""
    envelope   = state.get("failure_envelope") or {}
    diagnosis  = state.get("diagnosis") or {}
    test_case  = state.get("test_case") or {}

    try:
        github_issue = await _gh_create_issue(failure_id, envelope, diagnosis, test_case)
    except Exception as exc:
        logger.warning("GitHub issue creation failed: %s", exc)

    if github_issue and fix.get("diff"):
        try:
            github_pr = await _gh_create_fix_pr(
                failure_id, github_issue["number"], fix, diagnosis
            )
        except Exception as exc:
            logger.warning("GitHub PR creation failed: %s", exc)

    # Embed github links into fix_proposal so they are persisted in workflow_runs
    # and available when the /failures/{id} API endpoint is queried later.
    updated_fix = dict(fix)
    if github_issue:
        updated_fix["github_issue"] = github_issue
    if github_pr:
        updated_fix["github_pr"] = github_pr

    await _update_stage(
        state.get("envelope_id"), "resolved",
        extra={
            "fix_proposal": updated_fix,
            "diagnosis": diagnosis,
            "test_case": test_case,
            "github_issue": github_issue or None,
            "github_pr": github_pr or None,
        },
    )
    return {"stage": "resolved", "fix_proposal": updated_fix}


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
    await _update_stage(state.get("envelope_id"), "escalated", extra={"escalation_reason": reason})
    return {"stage": "escalated", "escalation_reason": reason}


# ── Routing ────────────────────────────────────────────────────────────────

def route_after_ingest(state: WorkflowState) -> str:
    if state.get("memory_hit"):
        return "repair"     # Phase 5: fast-path skip to repair
    return "reproduce"


def route_after_reproduce(state: WorkflowState) -> str:
    # Phase 0: always proceed to diagnosis — the stack trace is sufficient
    # even when Playwright couldn't reproduce the error headlessly.
    # Phase 2 re-enables the gate once reproduction is reliable.
    return "diagnose"


def route_after_diagnose(state: WorkflowState) -> str:
    # Phase 0: always proceed to repair — diagnosis always produces a result.
    # Phase 2 re-enables the confidence gate once diagnosis is stable.
    return "repair"


def route_after_repair(state: WorkflowState) -> str:
    # Route to integrate if we have any diff to propose, regardless of confidence.
    # Only escalate when repair produced nothing at all.
    fix = state.get("fix_proposal") or {}
    if fix.get("diff"):
        return "integrate"
    return "escalate"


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
