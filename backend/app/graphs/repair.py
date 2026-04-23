"""
repair.py — Repair Engine (LangGraph Subgraph)

Phase 0: generate → apply → verify loop with max 3 attempts.
  [construct_brief] → [generate_fix] → [apply_diff] → [run_reproduction_test]
    ├─ PASS → [produce_fix_proposal] → END
    ├─ FAIL, attempts < N → [analyze_test_failure] → [generate_fix]
    └─ FAIL, attempts = N → [escalate] → END

Phase 4 adds: [run_adjacent_tests], [run_regression_tests].
"""
from __future__ import annotations
import asyncio
import json
import re
import uuid
import logging
from pathlib import Path
from typing import Any

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from langgraph.graph import StateGraph, END

from app.graphs.state import RepairState
from app.tools.code_tools import read_source_file, write_source_file
from app.tools.playwright_runner import run_test_case
from app.config import settings

logger = logging.getLogger(__name__)

REPAIR_SYSTEM_PROMPT = """\
You are a coding agent that fixes bugs in React/TypeScript applications.

You will receive a Repair Brief describing:
  • The diagnosed root cause
  • The affected source file
  • Repair constraints (what must not change)

Produce a JSON fix with this exact shape:
{
  "file_path": "src/...",
  "original": "<exact string in the file to replace — must match verbatim>",
  "replacement": "<fixed version of that string>",
  "explanation": "<one sentence describing the fix>",
  "confidence": <0.0–1.0>
}

Rules:
  • The "original" field must be an exact substring of the source file.
  • The fix must be minimal — change only what is needed.
  • Do not rename variables or reorganize unrelated code.
  • If the bug is a missing null/undefined guard, add ONLY the guard.
"""

ANALYZE_FAILURE_PROMPT = """\
A repair attempt failed verification. Review the previous diff and the test failure,
then explain in one paragraph what was wrong with the fix and what should be different.
"""


# ── Nodes ──────────────────────────────────────────────────────────────────

async def construct_brief(state: RepairState) -> dict[str, Any]:
    """
    Assemble the repair brief from the DiagnosisDocument + source file.
    Phase 5 adds: inject top-K similar fix patterns from Tier 3 memory.
    """
    diagnosis = state["diagnosis"]
    affected = diagnosis.get("affected_component", {})
    file_path = affected.get("file_path", "")

    source = read_source_file(file_path) if file_path else "(source not available)"

    memory_section = ""
    if state.get("memory_context"):
        patterns = state["memory_context"][:2]
        memory_section = "\n\nSIMILAR HISTORICAL FIXES (for reference):\n" + "\n---\n".join(
            f"Root cause: {p.get('root_cause_class')}\n"
            f"Fix pattern: {p.get('fix_pattern')}\n"
            f"Diff: {json.dumps(p.get('fix_diff', []), indent=2)}"
            for p in patterns
        )

    brief = (
        f"ROOT CAUSE:\n{diagnosis.get('root_cause', {}).get('explanation', '')}\n\n"
        f"CLASSIFICATION: {diagnosis.get('root_cause', {}).get('classification', '')}\n\n"
        f"FAILURE CONDITION:\n{diagnosis.get('failure_condition', '')}\n\n"
        f"AFFECTED FILE: {file_path}\n"
        f"FUNCTION: {affected.get('function_name', '')}\n"
        f"LINE: {affected.get('line_number', '')}\n\n"
        f"REPAIR CONSTRAINTS:\n"
        + "\n".join(f"  • {c}" for c in diagnosis.get("repair_constraints", []))
        + f"\n\nSOURCE FILE ({file_path}):\n```typescript\n{source}\n```"
        + memory_section
        + "\n\nGenerate the minimal fix as JSON."
    )

    return {
        "repair_brief": brief,
        "repair_attempts": 0,
        "source_files": {file_path: source} if file_path else {},
        "messages": [
            SystemMessage(content=REPAIR_SYSTEM_PROMPT),
            HumanMessage(content=brief),
        ],
    }


async def generate_fix(state: RepairState) -> dict[str, Any]:
    """Call Claude to generate (or revise) the fix diff."""
    llm = ChatAnthropic(
        model="claude-3-5-sonnet-20241022",
        api_key=settings.anthropic_api_key,
        temperature=0,
        max_tokens=2048,
    )

    messages = state["messages"]
    response = await llm.ainvoke(messages)
    content = response.content if isinstance(response.content, str) else str(response.content)

    # Parse the JSON fix from the response
    diff: list[dict] = []
    json_match = re.search(r'\{[\s\S]+?\}', content, re.DOTALL)
    if json_match:
        try:
            fix = json.loads(json_match.group(0))
            diff = [{
                "file_path": fix.get("file_path", ""),
                "original": fix.get("original", ""),
                "replacement": fix.get("replacement", ""),
                "explanation": fix.get("explanation", ""),
            }]
        except json.JSONDecodeError:
            logger.warning("Could not parse fix JSON from LLM response")

    return {
        "current_diff": diff,
        "repair_attempts": state.get("repair_attempts", 0) + 1,
        "messages": list(messages) + [AIMessage(content=content)],
        "confidence": 0.0,  # updated by run_reproduction_test
    }


async def apply_diff(state: RepairState) -> dict[str, Any]:
    """
    Apply the generated diff to the mounted source directory.
    The Vite dev server will pick up the change via HMR.

    The original file content is stashed in source_files so that
    run_reproduction_test can revert it after verification.
    """
    diff = state.get("current_diff", [])
    source_files = dict(state.get("source_files", {}))

    for hunk in diff:
        file_path = hunk.get("file_path", "")
        original_content = hunk.get("original", "")
        replacement = hunk.get("replacement", "")

        if not file_path or not original_content:
            continue

        current = read_source_file(file_path)
        if not current:
            continue

        if original_content not in current:
            logger.warning(
                "apply_diff: original string not found in %s — LLM may have hallucinated",
                file_path,
            )
            continue

        patched = current.replace(original_content, replacement, 1)
        write_source_file(file_path, patched)

        # Stash original so we can revert after the test
        source_files[f"__original__{file_path}"] = current

    # Give Vite HMR a moment to reload
    await asyncio.sleep(3)

    return {"source_files": source_files}


async def run_reproduction_test(state: RepairState) -> dict[str, Any]:
    """
    Run the reproduction test against the patched app.
    After the test (pass or fail), revert all patched files.
    """
    test_case = state.get("diagnosis", {})   # we look up the test_case via diagnosis_ref
    # The test_case is passed through WorkflowState; for Phase 0 we retrieve it
    # from the repair_brief context (the playwright_script was stored in source_files).
    playwright_script = state.get("source_files", {}).get("__playwright_script__", "")
    failure_assertion = state.get("diagnosis", {}).get("failure_condition", "")

    # Run the test
    result = {"passed": False, "error_message": "no test script", "trace_path": ""}
    if playwright_script:
        try:
            result = await run_test_case(
                playwright_script=playwright_script,
                app_url=settings.demo_app_url,
                failure_assertion=failure_assertion,
                timeout_seconds=settings.reproduction_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("run_reproduction_test error: %s", exc)
            result = {"passed": False, "error_message": str(exc), "trace_path": ""}

    # Revert all patched files regardless of test outcome
    source_files = state.get("source_files", {})
    for key, original_content in source_files.items():
        if key.startswith("__original__"):
            real_path = key[len("__original__"):]
            try:
                write_source_file(real_path, original_content)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to revert %s: %s", real_path, exc)

    passed = result.get("passed", False)
    return {
        "verification_results": result,
        "confidence": 0.9 if passed else 0.0,
    }


async def analyze_test_failure(state: RepairState) -> dict[str, Any]:
    """
    When the reproduction test fails after a repair attempt:
    1. Append the failure output to messages.
    2. Ask Claude what was wrong with the fix.
    3. Append the observation — the next generate_fix call sees all of this.
    """
    result = state.get("verification_results", {})
    failure_msg = result.get("error_message", "unknown error")
    current_diff = state.get("current_diff", [])

    analysis_prompt = (
        f"The previous fix failed. Here is what happened:\n\n"
        f"TEST RESULT: FAIL\n"
        f"Error: {failure_msg}\n\n"
        f"PREVIOUS DIFF:\n{json.dumps(current_diff, indent=2)}\n\n"
        f"Explain what was wrong with the fix and what the corrected fix should be."
    )

    llm = ChatAnthropic(
        model="claude-3-5-sonnet-20241022",
        api_key=settings.anthropic_api_key,
        temperature=0,
        max_tokens=1024,
    )

    messages = list(state["messages"]) + [HumanMessage(content=analysis_prompt)]
    response = await llm.ainvoke(messages)
    content = response.content if isinstance(response.content, str) else str(response.content)

    observation = f"[Analysis of failed attempt {state.get('repair_attempts', 1)}]\n{content}"
    updated_messages = messages + [
        AIMessage(content=observation),
        HumanMessage(content="Based on this analysis, produce the corrected fix as JSON."),
    ]

    return {"messages": updated_messages}


async def produce_fix_proposal(state: RepairState) -> dict[str, Any]:
    """Package the verified diff as a FixProposal."""
    diff = state.get("current_diff", [])
    diagnosis = state.get("diagnosis", {})
    confidence = state.get("confidence", 0.0)

    verification = {
        "reproduction_test": "PASS" if confidence >= 0.8 else "FAIL",
        "adjacent_tests": [],
        "regression_tests": [],
    }

    # Phase 0 auto-merge criteria: high confidence + not a critical path
    file_path = diff[0].get("file_path", "") if diff else ""
    critical_paths = {"auth", "payment", "billing", "token", "password", "secret"}
    is_critical = any(c in file_path.lower() for c in critical_paths)
    auto_merge = confidence >= 0.95 and not is_critical

    fix_proposal = {
        "id": str(uuid.uuid4()),
        "diagnosis_ref": diagnosis.get("id", ""),
        "diff": diff,
        "verification_status": verification,
        "confidence": confidence,
        "auto_merge_eligible": auto_merge,
    }

    return {"fix_proposal": fix_proposal, "confidence": confidence}


async def escalate_repair(state: RepairState) -> dict[str, Any]:
    """Max attempts reached — escalate for human review."""
    logger.warning(
        "Repair exhausted %d attempts for diagnosis %s",
        state.get("repair_attempts", 0),
        state.get("diagnosis", {}).get("id", ""),
    )
    return {"confidence": 0.0}


# ── Routing ────────────────────────────────────────────────────────────────

def route_after_test(state: RepairState) -> str:
    passed = state.get("verification_results", {}).get("passed", False)
    attempts = state.get("repair_attempts", 0)
    max_attempts = settings.max_repair_attempts

    if passed:
        return "produce_fix_proposal"
    if attempts < max_attempts:
        return "analyze_test_failure"
    return "escalate"


# ── Graph builder ──────────────────────────────────────────────────────────

def build_repair_graph() -> Any:
    graph = StateGraph(RepairState)

    graph.add_node("construct_brief", construct_brief)
    graph.add_node("generate_fix", generate_fix)
    graph.add_node("apply_diff", apply_diff)
    graph.add_node("run_reproduction_test", run_reproduction_test)
    graph.add_node("analyze_test_failure", analyze_test_failure)
    graph.add_node("produce_fix_proposal", produce_fix_proposal)
    graph.add_node("escalate", escalate_repair)

    graph.set_entry_point("construct_brief")
    graph.add_edge("construct_brief", "generate_fix")
    graph.add_edge("generate_fix", "apply_diff")
    graph.add_edge("apply_diff", "run_reproduction_test")
    graph.add_conditional_edges("run_reproduction_test", route_after_test, {
        "produce_fix_proposal": "produce_fix_proposal",
        "analyze_test_failure": "analyze_test_failure",
        "escalate": "escalate",
    })
    graph.add_edge("analyze_test_failure", "generate_fix")
    graph.add_edge("produce_fix_proposal", END)
    graph.add_edge("escalate", END)

    return graph.compile()
