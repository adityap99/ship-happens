from __future__ import annotations
from typing import Any
from pydantic import BaseModel, Field
import uuid


class Viewport(BaseModel):
    width: int
    height: int


class ErrorInfo(BaseModel):
    message: str
    stack_trace: str = Field(alias="stackTrace", default="")
    source_maps_ref: str | None = Field(alias="sourceMapsRef", default=None)

    model_config = {"populate_by_name": True}


class Interaction(BaseModel):
    type: str          # navigate | click | fill | wait
    selector: str | None = None
    url: str | None = None
    value: str | None = None
    timestamp: str | int = ""


class DomSnapshot(BaseModel):
    initial: str = ""
    at_failure: str = Field(alias="atFailure", default="")

    model_config = {"populate_by_name": True}


class FailureEnvelope(BaseModel):
    """
    The canonical data contract between the browser SDK and the backend.
    Every field populated by the Phase 0 SDK; Phase 1 fills domSnapshot
    and networkLog from the full SDK.
    """
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    session_id: str = Field(alias="sessionId")
    timestamp: str
    app_version: str = Field(alias="appVersion", default="0.1.0")
    deployment_hash: str = Field(alias="deploymentHash", default="dev")
    browser: str = "unknown"
    viewport: Viewport = Field(default_factory=lambda: Viewport(width=1280, height=720))
    url: str
    error: ErrorInfo
    interaction_sequence: list[Interaction] = Field(alias="interactionSequence", default_factory=list)
    network_log: list[dict[str, Any]] = Field(alias="networkLog", default_factory=list)
    console_log: list[dict[str, Any]] = Field(alias="consoleLog", default_factory=list)
    dom_snapshot: DomSnapshot = Field(alias="domSnapshot", default_factory=DomSnapshot)

    model_config = {"populate_by_name": True}

    @property
    def fingerprint(self) -> str:
        """
        Stable hash for deduplication. Two envelopes with the same error
        message, top stack frame, and URL are considered the same failure.
        Phase 1 tightens this with a proper sha256 hash of the three fields.
        """
        top_frame = self.error.stack_trace.splitlines()[1] if self.error.stack_trace else ""
        return f"{self.error.message}|{top_frame}|{self.url}"
