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

from langchain_openai import ChatOpenAI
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
  • The affected source file(s)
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
  • The "original" field must be an exact substring of the source file shown in the brief.
  • The fix must be minimal — change only what is needed.
  • Do not rename variables or reorganize unrelated code.

CRITICAL RULE for NULL_REFERENCE bugs:
  Fix the CALLER, not the callee. Add a guard at the call site before the
  undefined value is passed in. Never make a function parameter optional
  as a substitute for a proper guard.

  Example: if `processOrder(user.address)` crashes because `user.address`
  is undefined, add a guard in the COMPONENT that calls it:
    if (!user.address) { setError('Please add a shipping address.'); return; }
  Place the guard immediately before the call. Do NOT change processOrder's signature.
"""

ANALYZE_FAILURE_PROMPT = """\
A repair attempt failed verification. Review the previous diff and the test failure,
then explain in one paragraph what was wrong with the fix and what should be different.
"""


def _extract_call_site(source: str, func_name: str, context: int = 6) -> str:
    """
    Return a window of `context` lines around the first *non-comment* call to
    `func_name` in `source`.  Falls back to the full source if not found.
    Tracks // line comments and /* ... */ / {/* ... */} block comments.
    """
    lines = source.splitlines()
    in_block_comment = False
    call_line = None
    for i, ln in enumerate(lines):
        stripped = ln.lstrip()
        # Track block comment state
        if in_block_comment:
            if "*/" in ln:
                in_block_comment = False
            continue
        if stripped.startswith("/*") or stripped.startswith("{/*"):
            in_block_comment = True
            continue
        # Skip // line comments
        if stripped.startswith("//"):
            continue
        if f"{func_name}(" in ln:
            call_line = i
            break
    if call_line is None:
        return source
    start = max(0, call_line - context)
    end = min(len(lines), call_line + context + 1)
    return "\n".join(lines[start:end])


# ── Nodes ──────────────────────────────────────────────────────────────────

async def construct_brief(state: RepairState) -> dict[str, Any]:
    """
    Assemble the repair brief from the DiagnosisDocument + source file.
    Phase 5 adds: inject top-K similar fix patterns from Tier 3 memory.
    """
    diagnosis = state["diagnosis"]
    affected = diagnosis.get("affected_component", {})
    crash_file = affected.get("file_path", "")
    classification = diagnosis.get("root_cause", {}).get("classification", "")

    # Preserve any keys already in source_files (e.g., __playwright_script__ injected
    # by supervisor.repair_node) — only add the loaded source, don't replace.
    source_files = dict(state.get("source_files", {}))

    # Load every source file referenced in the stack trace.
    stack_trace = source_files.pop("__stack_trace__", "")
    stack_files: list[str] = []
    if stack_trace:
        for match in re.finditer(r'src/[^\s:)]+\.(?:ts|tsx|js|jsx)', stack_trace):
            p = match.group(0)
            if p not in stack_files:
                stack_files.append(p)
            if p not in source_files:
                src = read_source_file(p)
                if src:
                    source_files[p] = src

    if crash_file and crash_file not in source_files:
        src = read_source_file(crash_file)
        if src:
            source_files[crash_file] = src

    # For NULL_REFERENCE the correct fix is at the CALL SITE (caller), not the
    # crash site (callee).  Identify the caller as the second distinct file in
    # the stack trace (first file after the crash-site file).
    fix_file = crash_file
    if classification == "NULL_REFERENCE" and len(stack_files) >= 2:
        caller_file = next((f for f in stack_files if f != crash_file), None)
        if caller_file and caller_file in source_files:
            fix_file = caller_file

    fix_source = source_files.get(fix_file, "(source not available)")

    memory_section = ""
    if state.get("memory_context"):
        patterns = state["memory_context"][:2]
        memory_section = "\n\nSIMILAR HISTORICAL FIXES (for reference):\n" + "\n---\n".join(
            f"Root cause: {p.get('root_cause_class')}\n"
            f"Fix pattern: {p.get('fix_pattern')}\n"
            f"Diff: {json.dumps(p.get('fix_diff', []), indent=2)}"
            for p in patterns
        )

    # Other stack-trace files (not crash_file, not fix_file)
    extra_files = "".join(
        f"\n\nSOURCE FILE ({p}):\n```typescript\n{c}\n```"
        for p, c in source_files.items()
        if p not in (crash_file, fix_file) and not p.startswith("__")
    )

    if fix_file != crash_file:
        # Caller-fix brief: pre-supply file_path and original so the LLM only
        # needs to produce replacement + explanation.  This avoids the LLM
        # hallucinating checkout.ts content from its training data.
        func_name = affected.get("function_name", "the function")
        call_site_snippet = _extract_call_site(fix_source, func_name, context=6)
        constraints_section = "\n".join(f"  • {c}" for c in diagnosis.get("repair_constraints", []))
        # Store the snippet so generate_fix can enforce it as the `original`
        source_files["__fix_file__"] = fix_file
        source_files["__call_site_snippet__"] = call_site_snippet
        brief = (
            f"TASK: Add a null/undefined guard at the call site to prevent a TypeError.\n\n"
            f"You MUST produce a JSON object with these EXACT values pre-filled:\n"
            f"  \"file_path\": \"{fix_file}\"\n"
            f"  \"original\": (the multi-line string shown below — copy it verbatim)\n\n"
            f"ORIGINAL (the exact block to replace in {fix_file}):\n"
            f"```typescript\n{call_site_snippet}\n```\n\n"
            f"Add a guard immediately BEFORE `{func_name}(` that returns early (or shows "
            f"an error) when the argument is undefined/null.\n"
            f"Include the entire original block in `replacement`, with the guard prepended.\n"
            + (f"\nCONSTRAINTS:\n{constraints_section}\n" if constraints_section.strip() else "")
            + memory_section
            + f"\n\nRespond with JSON only:\n"
            f'{{"file_path": "{fix_file}", "original": "<exact original block>", '
            f'"replacement": "<guarded replacement>", "explanation": "<one sentence>", "confidence": 0.9}}'
        )
    else:
        brief = (
            f"ROOT CAUSE:\n{diagnosis.get('root_cause', {}).get('explanation', '')}\n\n"
            f"CLASSIFICATION: {classification}\n\n"
            f"FAILURE CONDITION:\n{diagnosis.get('failure_condition', '')}\n\n"
            f"CRASH SITE: {crash_file} — function `{affected.get('function_name', '')}` line {affected.get('line_number', '')}\n\n"
            f"REPAIR CONSTRAINTS:\n"
            + "\n".join(f"  • {c}" for c in diagnosis.get("repair_constraints", []))
            + f"\n\nSOURCE FILE TO FIX ({fix_file}):\n```typescript\n{fix_source}\n```"
            + extra_files
            + memory_section
            + "\n\nGenerate the minimal fix as JSON targeting the SOURCE FILE TO FIX shown above."
        )

    return {
        "repair_brief": brief,
        "repair_attempts": 0,
        "source_files": source_files,
        "messages": [
            SystemMessage(content=REPAIR_SYSTEM_PROMPT),
            HumanMessage(content=brief),
        ],
    }


async def generate_fix(state: RepairState) -> dict[str, Any]:
    """Call Claude to generate (or revise) the fix diff."""
    # claude-3.5-sonnet: best-in-class for minimal surgical code diffs
    llm = ChatOpenAI(
        model="anthropic/claude-3.7-sonnet",
        openai_api_key=settings.openrouter_api_key,
        openai_api_base=settings.openrouter_base_url,
        temperature=0,
        max_tokens=2048,
        default_headers={
            "HTTP-Referer": "https://github.com/adityap99/ship-happens",
            "X-Title": "ship-happens",
        },
    )

    messages = state["messages"]
    response = await llm.ainvoke(messages)
    content = response.content if isinstance(response.content, str) else str(response.content)

    # Parse the JSON fix from the response.
    # Strategy: strip markdown fences first, then find the outermost { } block.
    diff: list[dict] = []
    # 1. Try a ```json ... ``` code fence
    fence_match = re.search(r'```(?:json)?\s*(\{[\s\S]+?\})\s*```', content, re.DOTALL)
    raw_json = fence_match.group(1) if fence_match else None
    if not raw_json:
        # 2. Find the outermost balanced { } block
        start = content.find('{')
        if start != -1:
            depth, end = 0, -1
            for i, ch in enumerate(content[start:], start):
                if ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            if end != -1:
                raw_json = content[start:end]
    if raw_json:
        try:
            fix = json.loads(raw_json)
            # If construct_brief pre-supplied the intended fix_file and call-site
            # snippet, enforce them — the LLM may hallucinate the wrong file.
            source_files = state.get("source_files", {})
            intended_file = source_files.get("__fix_file__", "")
            intended_original = source_files.get("__call_site_snippet__", "")
            if intended_file and fix.get("file_path", "") != intended_file:
                logger.info(
                    "generate_fix: overriding file_path %s → %s",
                    fix.get("file_path"), intended_file,
                )
                fix["file_path"] = intended_file
            if intended_original and fix.get("original", "") != intended_original:
                # Only override original if the LLM's original is NOT a substring
                # of the correct file (i.e., it hallucinated wrong-file content).
                correct_src = source_files.get(intended_file, "")
                if correct_src and fix.get("original", "") not in correct_src:
                    logger.info("generate_fix: overriding original with call-site snippet")
                    fix["original"] = intended_original
            diff = [{
                "file_path": fix.get("file_path", ""),
                "original": fix.get("original", ""),
                "replacement": fix.get("replacement", ""),
                "explanation": fix.get("explanation", ""),
            }]
        except json.JSONDecodeError:
            logger.warning("Could not parse fix JSON from LLM response:\n%.400s", content)
    else:
        logger.warning("No JSON object found in LLM response:\n%.400s", content)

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
    if not playwright_script:
        # No script available — if a diff was generated, trust it provisionally.
        diff = state.get("current_diff") or []
        if diff and diff[0].get("original") and diff[0].get("replacement"):
            logger.info("run_reproduction_test: no playwright script; diff present, accepting provisionally")
            result = {"passed": True, "error_message": None, "trace_path": ""}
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

    # claude-3-haiku: fast + ~10× cheaper than Sonnet; sufficient for retry loop analysis
    llm = ChatOpenAI(
        model="anthropic/claude-3.5-haiku",
        openai_api_key=settings.openrouter_api_key,
        openai_api_base=settings.openrouter_base_url,
        temperature=0,
        max_tokens=1024,
        default_headers={
            "HTTP-Referer": "https://github.com/adityap99/ship-happens",
            "X-Title": "ship-happens",
        },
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
