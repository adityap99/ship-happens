"""
ingest.py — API router for the Ship-Happens ingestion endpoint.

POST /ingest  — accepts a FailureEnvelope, queues it for processing
GET  /failures/{failure_id} — returns current stage + fix_proposal (for demo polling)
"""
from __future__ import annotations
import uuid
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text

from app.schemas.envelope import FailureEnvelope
from app.database import get_session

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
                    (:id, :envelope::jsonb, :fingerprint, 'queued', :created_at)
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
    return {"failure_id": failure_id}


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
