"""
ingest.py — API router for the Ship-Happens ingestion endpoint.

POST /ingest               — accepts a FailureEnvelope, queues it for processing
GET  /failures/stream      — SSE stream of pipeline stage events (push, no polling)
GET  /failures/latest      — snapshot of the most recent failure
GET  /failures/{failure_id} — returns current stage + fix_proposal (for demo scripts)
"""
from __future__ import annotations
import asyncio
import json
import uuid
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import text

from app.schemas.envelope import FailureEnvelope
from app.database import get_session
from app import events

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/ingest", status_code=202)
async def ingest(envelope: FailureEnvelope):
    """
    Receive a FailureEnvelope from the browser SDK.
    Store it with status='queued'; the background worker picks it up.
    """
    failure_id = str(uuid.uuid4())

    async with get_session() as session:
        await session.execute(
            text(
                """
                INSERT INTO failures
                    (id, envelope, fingerprint, status, created_at)
                VALUES
                    (:id, CAST(:envelope AS jsonb), :fingerprint, 'queued', :created_at)
                """
            ),
            {
                "id": failure_id,
                "envelope": envelope.model_dump_json(),
                "fingerprint": envelope.fingerprint,
                "created_at": datetime.now(timezone.utc),
            },
        )
        await session.commit()

    logger.info("Queued failure %s fingerprint=%s", failure_id, envelope.fingerprint)

    # Push an immediate SSE event so the dashboard lights up right away
    events.broadcast({
        "failure_id": failure_id,
        "status": "queued",
        "error_message": envelope.error.message,
        "error_stack": envelope.error.stack_trace,
        "url": envelope.url,
        "interaction_sequence": [i.model_dump() for i in envelope.interaction_sequence],
        "stage": None,
        "test_case": None,
        "diagnosis": None,
        "fix_proposal": None,
    })

    return {"failure_id": failure_id}


# ── List all failures ─────────────────────────────────────────────────────
@router.get("/failures")
async def list_failures():
    """
    Returns a summary list of all captured failures, newest first.
    Used by the dashboard sidebar.
    """
    async with get_session() as session:
        rows = await session.execute(
            text(
                """
                SELECT f.id AS failure_id, f.status, f.created_at, f.envelope,
                       wr.stage, wr.fix_proposal
                FROM failures f
                LEFT JOIN LATERAL (
                    SELECT stage, fix_proposal
                    FROM workflow_runs
                    WHERE failure_id = f.id
                    ORDER BY created_at DESC
                    LIMIT 1
                ) wr ON TRUE
                ORDER BY f.created_at DESC
                LIMIT 100
                """
            )
        )
        records = rows.mappings().all()

    result = []
    for r in records:
        raw = r["envelope"]
        env = (raw if isinstance(raw, dict) else __import__("json").loads(raw)) if raw else {}
        error = env.get("error", {})
        fp = r["fix_proposal"]
        fp = (fp if isinstance(fp, dict) else __import__("json").loads(fp)) if fp else None
        result.append({
            "failure_id": r["failure_id"],
            "status": r["status"],
            "stage": r["stage"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "error_message": error.get("message", ""),
            "url": env.get("url", ""),
            "has_fix": bool(fp and fp.get("diff")),
        })
    return result


# ── SSE stream — must be before /failures/{failure_id} ────────────────────

@router.get("/failures/stream")
async def stream_failures():
    """
    Server-Sent Events endpoint.  The dashboard connects once with EventSource
    and receives push events whenever the pipeline advances through a stage.
    Replaces the old setInterval / polling approach.
    """
    q = events.subscribe()

    async def generator():
        # Send the current state immediately on connect so the UI isn't blank
        try:
            async with get_session() as session:
                row = await session.execute(
                    text(
                        """
                        SELECT f.id AS failure_id, f.status, f.envelope, f.created_at,
                               wr.stage, wr.test_case, wr.diagnosis, wr.fix_proposal
                        FROM failures f
                        LEFT JOIN workflow_runs wr ON wr.failure_id = f.id
                        ORDER BY f.created_at DESC, wr.created_at DESC NULLS LAST
                        LIMIT 1
                        """
                    )
                )
                record = row.mappings().one_or_none()

            if record is not None:
                raw = record["envelope"]
                envelope = (raw if isinstance(raw, dict) else json.loads(raw)) if raw else {}
                error = envelope.get("error", {})
                initial = {
                    "failure_id": record["failure_id"],
                    "status": record["status"],
                    "error_message": error.get("message", ""),
                    "error_stack": error.get("stack_trace", error.get("stackTrace", "")),
                    "url": envelope.get("url", ""),
                    "interaction_sequence": envelope.get("interactionSequence", []),
                    "stage": record["stage"],
                    "test_case": record["test_case"],
                    "diagnosis": record["diagnosis"],
                    "fix_proposal": record["fix_proposal"],
                }
                yield f"data: {json.dumps(initial)}\n\n"
        except Exception as exc:
            logger.warning("SSE initial snapshot failed: %s", exc)

        # Stream subsequent events from the broadcast queue.
        # Disconnect is signalled by CancelledError from the ASGI server.
        keepalive_interval = 15  # seconds
        try:
            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=keepalive_interval)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    # keepalive comment to prevent proxy / browser from closing the connection
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            events.unsubscribe(q)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/failures/latest")
async def get_latest_failure():
    """
    Returns the most recent failure with its current stage and results.
    Used by the dashboard to auto-watch for new failures without knowing the failure_id.
    """
    async with get_session() as session:
        row = await session.execute(
            text(
                """
                SELECT f.id AS failure_id, f.status, f.envelope, f.created_at,
                       wr.stage, wr.test_case, wr.diagnosis, wr.fix_proposal
                FROM failures f
                LEFT JOIN workflow_runs wr ON wr.failure_id = f.id
                ORDER BY f.created_at DESC, wr.created_at DESC NULLS LAST
                LIMIT 1
                """
            )
        )
        record = row.mappings().one_or_none()

    if record is None:
        return {"failure_id": None, "status": "idle"}

    raw = record["envelope"]
    envelope = (raw if isinstance(raw, dict) else __import__("json").loads(raw)) if raw else {}
    error = envelope.get("error", {})

    return {
        "failure_id": record["failure_id"],
        "status": record["status"],
        "error_message": error.get("message", ""),
        "error_stack": error.get("stack_trace", error.get("stackTrace", "")),
        "url": envelope.get("url", ""),
        "interaction_sequence": envelope.get("interactionSequence", []),
        "stage": record["stage"],
        "test_case": record["test_case"],
        "diagnosis": record["diagnosis"],
        "fix_proposal": record["fix_proposal"],
    }


@router.get("/failures/{failure_id}")
async def get_failure(failure_id: str):
    """
    Poll endpoint for the demo script.
    Returns {stage, fix_proposal, diagnosis, test_case} for the given failure_id.
    """
    async with get_session() as session:
        row = await session.execute(
            text(
                """
                SELECT f.status, f.envelope,
                       wr.stage, wr.test_case, wr.diagnosis, wr.fix_proposal
                FROM failures f
                LEFT JOIN workflow_runs wr ON wr.failure_id = f.id
                WHERE f.id = :id
                ORDER BY wr.created_at DESC
                LIMIT 1
                """
            ),
            {"id": failure_id},
        )
        record = row.mappings().one_or_none()

    if record is None:
        raise HTTPException(status_code=404, detail="failure not found")

    return {
        "failure_id": failure_id,
        "status": record["status"],
        "stage": record["stage"],
        "test_case": record["test_case"],
        "diagnosis": record["diagnosis"],
        "fix_proposal": record["fix_proposal"],
    }
