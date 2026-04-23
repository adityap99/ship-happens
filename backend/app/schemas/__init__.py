from app.schemas.envelope import FailureEnvelope, Viewport, ErrorInfo, Interaction, DomSnapshot
from app.schemas.artifacts import (
    TestCase, DiagnosisDocument, FixProposal,
    AffectedComponent, RootCause, Evidence, DiffHunk, VerificationStatus,
)

__all__ = [
    "FailureEnvelope", "Viewport", "ErrorInfo", "Interaction", "DomSnapshot",
    "TestCase", "DiagnosisDocument", "FixProposal",
    "AffectedComponent", "RootCause", "Evidence", "DiffHunk", "VerificationStatus",
]
