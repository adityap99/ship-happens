"""
main.py — FastAPI application entrypoint.

Lifecycle:
  startup  → run DB migrations → start background worker
  shutdown → cancel worker task
"""
from __future__ import annotations
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.database import run_migrations
from app.routers import ingest_router
from app.worker import run_worker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

_worker_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _worker_task  # noqa: PLW0603

    # ── startup ────────────────────────────────────────────────────────────
    logger.info("Running DB migrations...")
    await run_migrations()
    logger.info("DB migrations complete")

    _worker_task = asyncio.create_task(run_worker(), name="ship-happens-worker")
    logger.info("Background worker started")

    yield

    # ── shutdown ───────────────────────────────────────────────────────────
    if _worker_task and not _worker_task.done():
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
    logger.info("Worker stopped")


app = FastAPI(
    title="Ship-Happens",
    version="0.1.0",
    description="Autonomous error remediation engine",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],      # demo only; restrict in production
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(ingest_router)

# ── Dashboard (standalone HTML, served from backend) ──────────────────────
_static_dir = Path(__file__).parent / "static"

@app.get("/dashboard", include_in_schema=False)
async def dashboard():
    return FileResponse(_static_dir / "dashboard.html")


@app.get("/healthz")
async def health():
    return {"status": "ok"}
