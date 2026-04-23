"""
worker.py — Background worker that drains the failures queue.

Runs as a single asyncio task started from main.py lifespan.
Polls the `failures` table for rows with status='queued', processes them
one at a time through the supervisor graph.

Phase 0: sequential processing, no concurrency limit.
Phase 2: replace sleep-poll with pg_notify LISTEN/NOTIFY.
"""
from __future__ import annotations
import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from app.database import get_session
from app.graphs.supervisor import build_supervisor

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 2


async def _claim_next_failure() -> dict[str, Any] | None:
    """Atomically claim one queued failure (SELECT … FOR UPDATE SKIP LOCKED)."""
    async with get_session() as session:
        result = await session.execute(
            text(
                """
                UPDATE failures
                SET status = 'processing'
                WHERE id = (
                    SELECT id FROM failures
                    WHERE status = 'queued'
                    ORDER BY created_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, envelope
                """
            )
        )
        row = result.mappings().one_or_none()
        await session.commit()

    if row is None:
        return None

    failure_id = row["id"]
    raw_envelope = row["envelope"]
    envelope = json.loads(raw_envelope) if isinstance(raw_envelope, str) else raw_envelope

    return {"id": failure_id, "envelope": envelope}


async def _run_supervisor(failure_id: str, envelope: dict) -> dict[str, Any]:
    """Run the supervisor graph for a single failure."""
    # The checkpointer is omitted in Phase 0 (stateless within a single run).
    # Phase 2: pass AsyncPostgresSaver for durable mid-run checkpointing.
    supervisor = build_supervisor(checkpointer=None)

    run_id = str(uuid.uuid4())
    config = {
        "configurable": {
            "thread_id": run_id,
        }
    }

    state = {
        "failure_envelope": envelope,
        "envelope_id": failure_id,
        "stage": "queued",
        "memory_hit": None,
        "test_case": None,
        "diagnosis": None,
        "fix_proposal": None,
        "confidence": 1.0,
        "escalation_reason": None,
    }

    result = await supervisor.ainvoke(state, config=config)
    return {"run_id": run_id, "result": result}


async def _persist_run(
    failure_id: str, run_id: str, result: dict[str, Any], status: str
) -> None:
    """Write the workflow_runs row and update failures.status."""
    state = result.get("result", {})

    async with get_session() as session:
        await session.execute(
            text(
                """
                INSERT INTO workflow_runs
                    (id, failure_id, stage, test_case, diagnosis, fix_proposal,
                     created_at, completed_at)
                VALUES
                    (:id, :failure_id, :stage,
                     CAST(:test_case AS jsonb), CAST(:diagnosis AS jsonb), CAST(:fix_proposal AS jsonb),
                     :created_at, :completed_at)
                """
            ),
            {
                "id": run_id,
                "failure_id": failure_id,
                "stage": state.get("stage", "unknown"),
                "test_case": json.dumps(state.get("test_case")),
                "diagnosis": json.dumps(state.get("diagnosis")),
                "fix_proposal": json.dumps(state.get("fix_proposal")),
                "created_at": datetime.now(timezone.utc),
                "completed_at": datetime.now(timezone.utc),
            },
        )
        await session.execute(
            text("UPDATE failures SET status = :status WHERE id = :id"),
            {"status": status, "id": failure_id},
        )
        await session.commit()


async def run_worker() -> None:
    """Main loop. Runs forever until cancellation."""
    logger.info("Worker started, polling every %ds", POLL_INTERVAL_SECONDS)

    while True:
        try:
            claimed = await _claim_next_failure()

            if claimed is None:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                continue

            failure_id = claimed["id"]
            envelope = claimed["envelope"]
            logger.info("Processing failure %s", failure_id)

            try:
                run_data = await _run_supervisor(failure_id, envelope)
                final_stage = run_data["result"].get("stage", "unknown")
                status = "resolved" if final_stage == "resolved" else "escalated"
                await _persist_run(failure_id, run_data["run_id"], run_data, status)
                logger.info(
                    "Completed failure %s → stage=%s", failure_id, final_stage
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Worker error on failure %s: %s", failure_id, exc, exc_info=True)
                async with get_session() as session:
                    await session.execute(
                        text("UPDATE failures SET status = 'error' WHERE id = :id"),
                        {"id": failure_id},
                    )
                    await session.commit()

        except asyncio.CancelledError:
            logger.info("Worker cancelled, shutting down")
            return
        except Exception as exc:  # noqa: BLE001
            logger.error("Unhandled worker loop error: %s", exc, exc_info=True)
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
