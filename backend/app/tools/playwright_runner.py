"""
playwright_runner.py — browser automation for the Reproduction and Repair subgraphs.

The runner:
  1. Launches headless Chromium in a fresh browser context.
  2. Sets up route() interceptors from the recorded network log.
  3. Replays the interaction sequence from the FailureEnvelope.
  4. Checks whether the expected error was thrown.
  5. Returns screenshots and a Playwright trace path.

All network requests NOT covered by the mock log are blocked by default
(unless they target the demo app itself), ensuring the sandbox has no
live external network access.
"""
from __future__ import annotations
import asyncio
import base64
import json
import re
import uuid
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright, BrowserContext, Route, Request


TRACES_DIR = Path("/tmp/sh-traces")
TRACES_DIR.mkdir(parents=True, exist_ok=True)


async def _setup_network_mocks(context: BrowserContext, network_log: list[dict]) -> None:
    """
    Register route handlers that replay recorded API responses.
    Requests not in the log are allowed through to the demo app origin;
    all other external requests are aborted.
    """
    mock_map: dict[str, dict] = {entry["url"]: entry for entry in network_log if "url" in entry}

    async def handle(route: Route, request: Request) -> None:
        url = request.url
        # Exact match first
        if url in mock_map:
            entry = mock_map[url]
            await route.fulfill(
                status=entry.get("status", 200),
                headers=entry.get("response_headers", {"content-type": "application/json"}),
                body=json.dumps(entry.get("response_body", {}))
                if isinstance(entry.get("response_body"), dict)
                else str(entry.get("response_body", "")),
            )
            return

        # Allow the demo app itself and its Vite dev server assets
        if re.search(r'localhost:(3000|5173)|demo-app:\d+|127\.0\.0\.1:(3000|5173)', url):
            await route.continue_()
            return

        # Block all other external requests — closed sandbox
        await route.abort()

    await context.route("**/*", handle)


async def _replay_interactions(page: Any, interactions: list[dict]) -> None:
    """Execute a recorded interaction sequence using Playwright."""
    for action in interactions:
        itype = action.get("type", "")
        try:
            if itype == "navigate":
                await page.goto(action["url"], wait_until="domcontentloaded", timeout=15_000)
            elif itype == "click":
                selector = action.get("selector", "")
                if selector:
                    await page.wait_for_selector(selector, timeout=5_000)
                    await page.click(selector)
            elif itype == "fill":
                selector = action.get("selector", "")
                value = action.get("value", "")
                if selector:
                    await page.fill(selector, value)
            # Small pause between actions to let React re-render
            await asyncio.sleep(0.15)
        except Exception as exc:  # noqa: BLE001
            # Don't abort the whole replay on a single interaction failure —
            # the agent will assess whether the target error still occurred.
            pass


async def run_reproduction(
    app_url: str,
    interaction_sequence: list[dict],
    network_log: list[dict],
    expected_error_substring: str,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """
    Reproduce a captured failure in an isolated Playwright session.

    Returns a result dict:
        reproduced:     bool
        error_message:  str | None
        screenshot:     base64-encoded PNG
        trace_path:     str (path to .zip trace file)
        playwright_script: str (human-readable script showing what was replayed)
    """
    trace_id = str(uuid.uuid4())
    trace_path = str(TRACES_DIR / f"{trace_id}.zip")
    captured_errors: list[str] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
        )

        await _setup_network_mocks(context, network_log)

        page = await context.new_page()
        # Capture errors both via pageerror (unhandled) and a window.onerror
        # init script (catches errors re-thrown by React's event system).
        await page.add_init_script("""
            window.__shipHappensErrors = [];
            const _orig = window.onerror;
            window.onerror = function(msg, src, line, col, err) {
                window.__shipHappensErrors.push(err ? err.toString() : String(msg));
                if (_orig) return _orig.apply(this, arguments);
            };
            window.addEventListener('error', function(e) {
                const s = e.error ? e.error.toString() : e.message;
                if (s) window.__shipHappensErrors.push(s);
            });
        """)
        page.on("pageerror", lambda err: captured_errors.append(str(err)))

        await context.tracing.start(screenshots=True, snapshots=True, sources=True)

        try:
            await page.goto(app_url, wait_until="domcontentloaded", timeout=15_000)
            await _replay_interactions(page, interaction_sequence)

            # Give async JS a moment to settle
            await asyncio.sleep(0.5)

            # Harvest errors from our init script (catches unhandled errors)
            js_errors = await page.evaluate("window.__shipHappensErrors || []")
            captured_errors.extend(js_errors)

            # Also poll the Ship Happens SDK buffer — the demo app's try/catch
            # swallows errors before they reach window.onerror, but the SDK
            # captures them explicitly. We read the buffer the SDK fills.
            sdk_errors = await page.evaluate("""
                () => {
                    const buf = window.__shipHappensCaptured || [];
                    return buf.map(e => e.message || String(e));
                }
            """)
            captured_errors.extend(sdk_errors)

            screenshot_bytes = await page.screenshot(full_page=True)
        except Exception as exc:  # noqa: BLE001
            captured_errors.append(str(exc))
            screenshot_bytes = b""
        finally:
            await context.tracing.stop(path=trace_path)
            await browser.close()

    reproduced = any(
        expected_error_substring.lower() in err.lower()
        for err in captured_errors
    )

    # Generate a human-readable Playwright script for the TestCase artifact
    script_lines = [
        "from playwright.sync_api import sync_playwright",
        "",
        "def test_reproduction():",
        f'    """Reproduced from Ship Happens envelope."""',
        "    with sync_playwright() as p:",
        "        browser = p.chromium.launch(headless=True)",
        "        page = browser.new_page()",
        "        errors = []",
        "        page.on('pageerror', lambda e: errors.append(e.message))",
        f'        page.goto("{app_url}")',
    ]
    for action in interaction_sequence:
        itype = action.get("type", "")
        if itype == "click":
            script_lines.append(f'        page.click("{action.get("selector", "")}")')
        elif itype == "fill":
            script_lines.append(f'        page.fill("{action.get("selector", "")}", "{action.get("value", "")}")')
        elif itype == "navigate":
            script_lines.append(f'        page.goto("{action.get("url", "")}")')
    script_lines += [
        f'        assert any("{expected_error_substring}" in e for e in errors), f"Expected error not found. Got: {{errors}}"',
        "        browser.close()",
    ]

    return {
        "reproduced": reproduced,
        "error_message": captured_errors[0] if captured_errors else None,
        "screenshot": base64.b64encode(screenshot_bytes).decode() if screenshot_bytes else "",
        "trace_path": trace_path,
        "playwright_script": "\n".join(script_lines),
    }


async def run_test_case(
    playwright_script: str,
    app_url: str,
    failure_assertion: str,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """
    Run a previously generated Playwright script against the current app state.
    Used by the Repair subgraph to verify that a patch fixes the failure.

    Returns: {passed: bool, error_message: str | None, trace_path: str}
    """
    # Re-run the same reproduction to confirm error is gone
    # (After the repair patch is applied, the error should not fire)
    captured_errors: list[str] = []
    trace_id = str(uuid.uuid4())
    trace_path = str(TRACES_DIR / f"{trace_id}-verify.zip")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1280, "height": 800})
        page = await context.new_page()
        page.on("pageerror", lambda err: captured_errors.append(str(err)))

        await context.tracing.start(screenshots=True, snapshots=True)

        try:
            # Parse and re-execute the recorded interactions from the script
            lines = playwright_script.splitlines()
            for line in lines:
                line = line.strip()
                if line.startswith("page.goto("):
                    url = line[10:].rstrip(")").strip('"\'')
                    await page.goto(url, wait_until="domcontentloaded", timeout=15_000)
                elif line.startswith("page.click("):
                    sel = line[11:].rstrip(")").strip('"\'')
                    await page.wait_for_selector(sel, timeout=5_000)
                    await page.click(sel)
                    await asyncio.sleep(0.15)
                elif line.startswith("page.fill("):
                    parts = line[10:].rstrip(")").split('", "')
                    if len(parts) == 2:
                        sel = parts[0].strip('"\'')
                        val = parts[1].strip('"\'')
                        await page.fill(sel, val)
            await asyncio.sleep(0.5)
        except Exception as exc:  # noqa: BLE001
            captured_errors.append(str(exc))
        finally:
            await context.tracing.stop(path=trace_path)
            await browser.close()

    error_present = any(
        failure_assertion.lower() in e.lower() for e in captured_errors
    )
    return {
        "passed": not error_present,
        "error_message": captured_errors[0] if captured_errors else None,
        "trace_path": trace_path,
    }
