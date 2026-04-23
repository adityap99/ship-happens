"""
diagnosis.py — Diagnosis Engine (LangGraph Subgraph)

Phase 0: single ReAct agent with two tools (analyze_stack_trace, fetch_source_file).
Phase 3 replaces this with three parallel specialist agents (DOM, Network, Code)
dispatched via Send() and reconciled through a synthesis node.

Graph:
  [prepare_context] → [run_agent] → [produce_diagnosis] → END
"""
from __future__ import annotations
import json
import uuid
import logging
import re
from typing import Any

from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.output_parsers import JsonOutputParser
from langgraph.graph import StateGraph, END
from langgraph.prebuilt import create_react_agent

from app.graphs.state import DiagnosisState
from app.tools.code_tools import fetch_source_file, analyze_stack_trace, read_source_file
from app.config import settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are a debugging agent for a React/TypeScript application.

Your job is to identify the root cause of a JavaScript error using two tools:
  • analyze_stack_trace — parses the stack trace and identifies the failing frame
  • fetch_source_file   — reads source code from the repository

After using the tools, produce a structured JSON diagnosis with this exact shape:
{
  "affected_component": {
    "file_path": "src/...",
    "function_name": "...",
    "line_number": <int>,
    "code_snippet": "..."
  },
  "failure_condition": "<precise human-readable description of when/why this fails>",
  "root_cause": {
    "classification": "<NULL_REFERENCE | API_CONTRACT_MISMATCH | RACE_CONDITION | MISSING_ERROR_HANDLER | STATE_CORRUPTION | NETWORK_DEPENDENCY_FAILURE>",
    "explanation": "<detailed explanation>",
    "confidence": <0.0–1.0>,
    "evidence_chain": [
      {"signal": "code", "observation": "..."},
      {"signal": "stack_trace", "observation": "..."}
    ]
  },
  "adjacent_risks": [],
  "repair_constraints": ["<what must not change>"]
}

Be precise. Only classify once you have read the relevant source file.
"""


# ── Nodes ──────────────────────────────────────────────────────────────────

async def prepare_context(state: DiagnosisState) -> dict[str, Any]:
    """
    Load source files referenced in the stack trace and assemble
    the initial prompt for the diagnosis agent.
    """
    envelope = state["failure_envelope"]
    stack_trace = envelope.get("error", {}).get("stack_trace", "") or \
                  envelope.get("error", {}).get("stackTrace", "")

    # Eagerly fetch the first two source files mentioned in the stack trace
    # so the agent has immediate context without having to call fetch_source_file first.
    source_files: dict[str, str] = {}
    file_re = re.compile(r'src/[^\s:)]+\.(?:ts|tsx|js|jsx)')
    for match in file_re.finditer(stack_trace):
        path = match.group(0)
        if path not in source_files:
            content = read_source_file(path)
            if content:
                source_files[path] = content
        if len(source_files) >= 2:
            break

    prompt = (
        f"Error: {envelope.get('error', {}).get('message', '')}\n\n"
        f"Stack trace:\n{stack_trace}\n\n"
        f"Page URL: {envelope.get('url', '')}\n\n"
        + (
            "Pre-fetched source files:\n" +
            "\n\n".join(f"### {p}\n```\n{c}\n```" for p, c in source_files.items())
            if source_files else
            "Use the fetch_source_file tool to read the relevant source files."
        )
        + "\n\nProduce the JSON diagnosis described in your instructions."
    )

    return {
        "source_files": source_files,
        "messages": [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=prompt),
        ],
    }


async def run_agent(state: DiagnosisState) -> dict[str, Any]:
    """
    Phase 0: single ReAct agent (Claude + two tools).
    Phase 3: replaced by three parallel specialists via Send().
    """
    llm = ChatOpenAI(
        model="anthropic/claude-3.7-sonnet",
        openai_api_key=settings.openrouter_api_key,
        openai_api_base=settings.openrouter_base_url,
        temperature=0,
        max_tokens=4096,
        default_headers={
            "HTTP-Referer": "https://github.com/adityap99/ship-happens",
            "X-Title": "ship-happens",
        },
    )
    agent = create_react_agent(llm, [fetch_source_file, analyze_stack_trace])

    result = await agent.ainvoke({"messages": state["messages"]})
    return {"messages": result["messages"]}


async def produce_diagnosis(state: DiagnosisState) -> dict[str, Any]:
    """
    Extract structured JSON from the agent's final message and build
    the DiagnosisDocument dict.
    """
    messages = state.get("messages", [])
    last_content = ""
    for msg in reversed(messages):
        if hasattr(msg, "content") and isinstance(msg.content, str):
            last_content = msg.content
            break

    # Extract JSON block from the agent's response
    diagnosis_dict: dict[str, Any] = {}
    json_match = re.search(r'\{[\s\S]+\}', last_content)
    if json_match:
        try:
            diagnosis_dict = json.loads(json_match.group(0))
        except json.JSONDecodeError:
            logger.warning("Failed to parse diagnosis JSON; using fallback structure")

    if not diagnosis_dict:
        # Fallback: build a minimal diagnosis from what we know
        envelope = state["failure_envelope"]
        diagnosis_dict = {
            "affected_component": {
                "file_path": "unknown",
                "function_name": "unknown",
                "line_number": 0,
                "code_snippet": "",
            },
            "failure_condition": envelope.get("error", {}).get("message", ""),
            "root_cause": {
                "classification": "NULL_REFERENCE",
                "explanation": "Agent could not produce structured diagnosis.",
                "confidence": 0.3,
                "evidence_chain": [],
            },
            "adjacent_risks": [],
            "repair_constraints": [],
        }

    diagnosis_dict["id"] = str(uuid.uuid4())
    diagnosis_dict["test_case_ref"] = state.get("test_case", {}).get("id", "")

    confidence = float(
        diagnosis_dict.get("root_cause", {}).get("confidence", 0.5)
    )

    return {"diagnosis": diagnosis_dict, "confidence": confidence}


# ── Graph builder ──────────────────────────────────────────────────────────

def build_diagnosis_graph() -> Any:
    graph = StateGraph(DiagnosisState)

    graph.add_node("prepare_context", prepare_context)
    graph.add_node("run_agent", run_agent)
    graph.add_node("produce_diagnosis", produce_diagnosis)

    graph.set_entry_point("prepare_context")
    graph.add_edge("prepare_context", "run_agent")
    graph.add_edge("run_agent", "produce_diagnosis")
    graph.add_edge("produce_diagnosis", END)

    return graph.compile()
