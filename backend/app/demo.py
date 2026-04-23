"""
demo.py — CLI trigger for the Phase 0 demo.

Injects a pre-built FailureEnvelope for the seeded TypeError bug
(user skips address step → processOrder crashes on undefined.street),
then polls GET /failures/{id} every 2 seconds and prints the final diff.

Usage:
    python -m app.demo
    # or via Makefile:
    make trigger
"""
from __future__ import annotations
import asyncio
import json
import sys
import time
from datetime import datetime, timezone

import httpx

BACKEND_URL = "http://localhost:8000"

# ── Seeded envelope ────────────────────────────────────────────────────────
#
# Simulates the FailureEnvelope that the browser SDK would produce when a
# user navigates the checkout, clicks "Skip address", then "Place order".

SEEDED_ENVELOPE = {
    "id": "demo-001",
    "timestamp": datetime.now(timezone.utc).isoformat(),
    "url": "http://localhost:3000/checkout",
    "userAgent": "Mozilla/5.0 (demo)",
    "error": {
        "message": "TypeError: Cannot read properties of undefined (reading 'street')",
        "name": "TypeError",
        "stackTrace": (
            "TypeError: Cannot read properties of undefined (reading 'street')\n"
            "    at processOrder (src/lib/checkout.ts:8:20)\n"
            "    at handlePlaceOrder (src/components/CheckoutStepper.tsx:74:5)\n"
            "    at HTMLButtonElement.onClick (src/components/CheckoutStepper.tsx:120:9)"
        ),
    },
    "interactionSequence": [
        {
            "type": "navigate",
            "url": "http://localhost:3000/checkout",
            "timestamp": 0,
        },
        {
            "type": "click",
            "selector": "[data-testid='continue-to-shipping']",
            "timestamp": 800,
        },
        {
            "type": "click",
            "selector": "[data-testid='skip-address']",
            "timestamp": 1600,
        },
        {
            "type": "click",
            "selector": "[data-testid='place-order']",
            "timestamp": 2400,
        },
    ],
    "networkLog": [],
    "sessionId": "demo-session-001",
    "userId": "demo-user-001",
}


def _print_section(title: str, content: str) -> None:
    width = 70
    print("\n" + "─" * width)
    print(f"  {title}")
    print("─" * width)
    print(content)


async def run_demo() -> None:
    async with httpx.AsyncClient(timeout=10.0) as client:
        # ── Step 1: Inject the failure ─────────────────────────────────────
        print("\n[ship-happens demo]  Injecting seeded TypeError...\n")
        resp = await client.post(f"{BACKEND_URL}/ingest", json=SEEDED_ENVELOPE)

        if resp.status_code != 202:
            print(f"ERROR: /ingest returned {resp.status_code}\n{resp.text}")
            sys.exit(1)

        failure_id = resp.json()["failure_id"]
        print(f"  Failure queued: {failure_id}")

        # ── Step 2: Poll until resolved ────────────────────────────────────
        print("\n  Waiting for the autonomous loop to complete...\n")
        start = time.monotonic()

        while True:
            await asyncio.sleep(2)
            elapsed = time.monotonic() - start

            poll = await client.get(f"{BACKEND_URL}/failures/{failure_id}")
            if poll.status_code != 200:
                print(f"  Poll error {poll.status_code}")
                continue

            data = poll.json()
            stage = data.get("stage") or data.get("status") or "unknown"
            print(f"  [{elapsed:5.1f}s]  stage={stage}")

            if stage in {"resolved", "escalated", "error"}:
                break

            if elapsed > 200:
                print("  Timeout waiting for resolution")
                sys.exit(1)

        # ── Step 3: Print results ──────────────────────────────────────────
        print(f"\n  Total time: {elapsed:.1f}s")

        if data.get("test_case"):
            tc = data["test_case"]
            _print_section("REPRODUCTION TEST CASE", (
                f"  reproduced : {tc.get('reproduced')}\n"
                f"  confidence : {tc.get('confidence')}\n"
                f"  assertion  : {tc.get('failure_assertion', '')[:80]}"
            ))

        if data.get("diagnosis"):
            dx = data["diagnosis"]
            rc = dx.get("root_cause", {})
            _print_section("DIAGNOSIS", (
                f"  classification : {rc.get('classification')}\n"
                f"  confidence     : {rc.get('confidence')}\n"
                f"  explanation    : {rc.get('explanation', '')[:120]}\n"
                f"  failure_cond   : {dx.get('failure_condition', '')[:120]}"
            ))

        if data.get("fix_proposal"):
            fp = data["fix_proposal"]
            _print_section("FIX PROPOSAL", (
                f"  confidence    : {fp.get('confidence')}\n"
                f"  auto_merge    : {fp.get('auto_merge_eligible')}\n"
                f"  verification  : {json.dumps(fp.get('verification_status', {}))}"
            ))
            for hunk in fp.get("diff", []):
                _print_section(f"DIFF  {hunk.get('file_path')}", (
                    f"  explanation: {hunk.get('explanation', '')}\n\n"
                    "  --- (original)\n"
                    + "\n".join(f"  - {l}" for l in hunk.get("original", "").splitlines())
                    + "\n\n  +++ (replacement)\n"
                    + "\n".join(f"  + {l}" for l in hunk.get("replacement", "").splitlines())
                ))
        elif stage == "escalated":
            print("\n  ESCALATED — confidence below threshold; human review required.")

    print("\n" + "─" * 70 + "\n")


if __name__ == "__main__":
    asyncio.run(run_demo())
