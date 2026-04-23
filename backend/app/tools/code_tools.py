"""
code_tools.py — tools available to the Diagnosis agent for code analysis.

Phase 0: fetch_source_file reads from DEMO_SRC_PATH (bind-mounted demo app source).
Phase 3: trace_call_graph and diff_dom_snapshots are added for parallel specialists.
"""
from __future__ import annotations
import re
from pathlib import Path
from langchain_core.tools import tool
from app.config import settings


def _resolve_path(raw_path: str) -> Path:
    """
    Normalise a path from a JS stack trace to an absolute path on disk.

    Stack trace paths look like:
      src/lib/checkout.ts
      /src/lib/checkout.ts
      http://localhost:3000/src/lib/checkout.ts?t=123456
    """
    # Strip URL prefix and query string
    path = re.sub(r'^https?://[^/]+', '', raw_path)
    path = path.split('?')[0].lstrip('/')

    base = Path(settings.demo_src_path).resolve()
    # Remove leading "src/" if the base already ends with "src"
    if path.startswith('src/') and base.name == 'src':
        path = path[4:]

    return base / path


@tool
def fetch_source_file(file_path: str, context_lines: int = 40) -> str:
    """
    Fetch source code from the demo app repository.

    Args:
        file_path: Path from the JS stack trace (e.g. "src/lib/checkout.ts").
        context_lines: Number of lines to return (default 40).

    Returns:
        Source code with line numbers, or an error message.
    """
    resolved = _resolve_path(file_path)
    if not resolved.exists():
        return f"ERROR: file not found at {resolved}"

    lines = resolved.read_text().splitlines()
    numbered = [f"{i + 1:4d} │ {line}" for i, line in enumerate(lines)]
    if len(numbered) > context_lines:
        numbered = numbered[:context_lines] + [f"... ({len(lines) - context_lines} more lines)"]
    return "\n".join(numbered)


@tool
def analyze_stack_trace(stack_trace: str) -> str:
    """
    Parse a JavaScript stack trace and return structured information about
    the failing file, function, and line number.

    Args:
        stack_trace: Raw JS stack trace string.

    Returns:
        Formatted summary of the top 5 stack frames.
    """
    lines = stack_trace.strip().splitlines()
    frames = []
    # Match "    at FunctionName (file:line:col)" or "    at file:line:col"
    frame_re = re.compile(r'at\s+(?:(?P<fn>[^\s(]+)\s+)?\(?(?P<loc>[^)]+)\)?')

    for line in lines[1:6]:   # skip the "Error: ..." message line
        m = frame_re.search(line)
        if m:
            fn = m.group('fn') or '<anonymous>'
            loc = m.group('loc')
            # Strip query strings and URL prefixes
            loc = re.sub(r'^https?://[^/]+/', '', loc)
            loc = loc.split('?')[0]
            frames.append(f"  {fn} @ {loc}")

    if not frames:
        return "Could not parse stack trace."

    return "Stack frames (top → bottom):\n" + "\n".join(frames)


def read_source_file(file_path: str) -> str:
    """
    Direct read (not a LangChain tool) — used by repair nodes that need
    to read source without going through the tool calling layer.
    """
    resolved = _resolve_path(file_path)
    if not resolved.exists():
        return ""
    return resolved.read_text()


def write_source_file(file_path: str, content: str) -> None:
    """
    Write content to the mounted source directory.
    Used by the repair engine to apply a patch before verification.
    Always paired with a revert in a try/finally block.
    """
    resolved = _resolve_path(file_path)
    resolved.write_text(content)
