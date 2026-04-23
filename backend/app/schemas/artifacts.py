from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any


@dataclass
class TestCase:
    """Output of the Reproduction subgraph."""
    id: str
    envelope_ref: str
    playwright_script: str          # executable Python Playwright test
    network_fixtures: list[dict]    # recorded request/response pairs
    failure_assertion: str          # the error message the test expects
    reproduced: bool
    confidence: float               # 0.0–1.0
    screenshot: str                 # base64-encoded PNG at moment of failure
    playwright_trace: str           # path to .zip trace file
    adjacent_cases: list["TestCase"] = field(default_factory=list)


@dataclass
class AffectedComponent:
    file_path: str
    function_name: str
    line_number: int
    code_snippet: str = ""


@dataclass
class Evidence:
    signal: str       # dom | network | code | console
    observation: str


@dataclass
class RootCause:
    # Controlled vocabulary — the set of classifications the repair brief
    # uses to look up historical fix patterns.
    classification: str   # NULL_REFERENCE | API_CONTRACT_MISMATCH |
                          # RACE_CONDITION | MISSING_ERROR_HANDLER |
                          # STATE_CORRUPTION | NETWORK_DEPENDENCY_FAILURE
    explanation: str
    confidence: float
    evidence_chain: list[Evidence] = field(default_factory=list)


@dataclass
class DiagnosisDocument:
    """Output of the Diagnosis subgraph."""
    id: str
    test_case_ref: str
    affected_component: AffectedComponent
    failure_condition: str          # human-readable precise statement
    root_cause: RootCause
    adjacent_risks: list[dict] = field(default_factory=list)
    repair_constraints: list[str] = field(default_factory=list)


@dataclass
class DiffHunk:
    file_path: str
    original: str       # exact string to replace (not line numbers — fragile)
    replacement: str    # what it becomes after the fix
    explanation: str


@dataclass
class VerificationStatus:
    reproduction_test: str  # PASS | FAIL | DEFERRED
    adjacent_tests: list[dict] = field(default_factory=list)
    regression_tests: list[dict] = field(default_factory=list)


@dataclass
class FixProposal:
    """Output of the Repair subgraph."""
    id: str
    diagnosis_ref: str
    diff: list[DiffHunk]
    verification_status: VerificationStatus
    confidence: float
    auto_merge_eligible: bool
