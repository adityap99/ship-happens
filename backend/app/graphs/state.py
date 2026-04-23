from __future__ import annotations
from typing import TypedDict, Optional, Any


class WorkflowState(TypedDict):
    # ── Input ──────────────────────────────────────────────────────────────
    envelope_id: str
    failure_envelope: dict[str, Any]          # FailureEnvelope as plain dict

    # ── Populated by subgraphs in sequence ────────────────────────────────
    test_case: Optional[dict[str, Any]]       # TestCase as plain dict
    diagnosis: Optional[dict[str, Any]]       # DiagnosisDocument as plain dict
    fix_proposal: Optional[dict[str, Any]]    # FixProposal as plain dict

    # ── Tier 3 memory fast-path ───────────────────────────────────────────
    # Set by [ingest] if an exact fingerprint match is found in the memory
    # store. The supervisor skips straight to repair_subgraph and seeds it
    # with the historical diff as a starting point.
    memory_hit: Optional[dict[str, Any]]

    # ── Control ───────────────────────────────────────────────────────────
    stage: str   # queued | reproducing | diagnosing | repairing | resolved | escalated
    confidence: float
    escalation_reason: Optional[str]
    human_feedback: Optional[dict[str, Any]]  # populated after interrupt/resume


class ReproductionState(TypedDict):
    envelope: dict[str, Any]
    sandbox_id: str
    fidelity_level: int           # 1 (exact) | 2 (relaxed timing) | 3 (pattern match)
    attempt_count: int
    failure_reproduced: bool
    test_case: Optional[dict[str, Any]]
    adjacent_cases: list[dict[str, Any]]
    confidence: float
    messages: list[Any]           # LangChain BaseMessage list


class DiagnosisState(TypedDict):
    test_case: dict[str, Any]
    failure_envelope: dict[str, Any]
    source_files: dict[str, str]  # filepath → source content
    messages: list[Any]
    diagnosis: Optional[dict[str, Any]]
    confidence: float


class RepairState(TypedDict):
    diagnosis: dict[str, Any]
    source_files: dict[str, str]
    repair_brief: str
    memory_context: Optional[list[dict[str, Any]]]  # top-K historical fix patterns
    current_diff: Optional[list[dict[str, Any]]]
    repair_attempts: int
    verification_results: Optional[dict[str, Any]]
    fix_proposal: Optional[dict[str, Any]]
    messages: list[Any]
    confidence: float
