"""
github_integration.py — Create GitHub issues and PRs for pipeline results.

Flow per failure:
  1. integrate_node calls create_issue()  → returns issue_number + issue_url
  2. integrate_node calls create_fix_pr() → applies diff hunks, commits on a
     new branch, opens a PR that references the issue.

The module is fully async-friendly: PyGithub calls are wrapped in
asyncio.to_thread() so they don't block the event loop.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import github as gh_module
from github import Auth, Github, GithubException

logger = logging.getLogger(__name__)

# ── Lazy-initialise the GitHub client so tests can omit the env var ────────

_github_client: Github | None = None
_github_repo = None   # github.Repository.Repository


def _get_repo():
    global _github_client, _github_repo
    if _github_repo is not None:
        return _github_repo

    token = os.environ.get("GITHUB_TOKEN", "")
    repo_name = os.environ.get("GITHUB_REPO", "")
    if not token or not repo_name:
        raise RuntimeError(
            "GITHUB_TOKEN and GITHUB_REPO must be set to use GitHub integration."
        )
    _github_client = Github(auth=Auth.Token(token))
    _github_repo = _github_client.get_repo(repo_name)
    return _github_repo


# ── Issue ──────────────────────────────────────────────────────────────────

def _build_issue_body(envelope: dict, diagnosis: dict, test_case: dict) -> str:
    error_msg  = (envelope.get("error") or {}).get("message", "Unknown error")
    stack      = (envelope.get("error") or {}).get("stack_trace") or \
                 (envelope.get("error") or {}).get("stackTrace", "")
    url        = envelope.get("context", {}).get("url", "")

    rc   = (diagnosis.get("root_cause") or {})
    comp = (diagnosis.get("affected_component") or {})
    cond = diagnosis.get("failure_condition", "")
    expl = (rc.get("explanation") or "")
    cls  = (rc.get("classification") or "")

    tc_assertion = (test_case or {}).get("failure_assertion", "")
    tc_confidence = (test_case or {}).get("confidence", 0)
    interactions = " → ".join(
        (i.get("selector", "") or i.get("type", "")).replace("[data-testid='", "").rstrip("']")
        for i in (envelope.get("interactionSequence") or [])
    )

    lines = [
        "## Bug Report — captured by Ship Happens",
        "",
        f"**Error:** `{error_msg}`",
    ]
    if url:
        lines += [f"**URL:** {url}"]
    if interactions:
        lines += [f"**Interaction sequence:** `{interactions}`"]
    if stack:
        lines += ["", "<details><summary>Stack trace</summary>", "", f"```\n{stack}\n```", "</details>"]

    lines += [
        "",
        "## Diagnosis",
        "",
    ]
    if cls:
        lines += [f"**Classification:** `{cls}`"]
    if comp.get("file_path"):
        lines += [f"**Location:** `{comp['file_path']}:{comp.get('line_number','')}` — `{comp.get('function_name','')}()`"]
    if cond:
        lines += [f"**Condition:** {cond}"]
    if expl:
        lines += [f"**Explanation:** {expl}"]

    if tc_assertion:
        lines += [
            "",
            "## Reproduction",
            "",
            f"**Assertion:** `{tc_assertion}`  ",
            f"**Confidence:** {round(tc_confidence * 100)}%",
        ]

    lines += [
        "",
        "---",
        "_Automatically filed by the [Ship Happens](https://github.com/adityap99/ship-happens-demo) autonomous repair pipeline._",
    ]
    return "\n".join(lines)


async def create_issue(
    failure_id: str,
    envelope: dict,
    diagnosis: dict,
    test_case: dict,
) -> dict[str, Any]:
    """Open a GitHub issue for a captured failure. Returns {number, url}."""

    def _create():
        repo = _get_repo()
        error_msg = (envelope.get("error") or {}).get("message", "Unknown error")
        title = f"[Ship Happens] {error_msg[:120]}"
        body  = _build_issue_body(envelope, diagnosis, test_case)
        labels: list[str] = []
        # Create labels on first use (ignore if already exist)
        for lname, lcolor in [("ship-happens", "6366f1"), ("bug", "d73a4a")]:
            try:
                repo.get_label(lname)
            except GithubException:
                try:
                    repo.create_label(lname, lcolor)
                except GithubException:
                    pass
            labels.append(lname)

        issue = repo.create_issue(title=title, body=body, labels=labels)
        logger.info("GitHub issue created: #%d  %s", issue.number, issue.html_url)
        return {"number": issue.number, "url": issue.html_url}

    return await asyncio.to_thread(_create)


# ── Pull Request ───────────────────────────────────────────────────────────

def _apply_diff_to_content(original_content: str, hunks: list[dict]) -> str:
    """Apply each hunk's replacement to the file content (simple string replace)."""
    result = original_content
    for hunk in hunks:
        orig = hunk.get("original", "")
        repl = hunk.get("replacement", "")
        if orig and orig in result:
            result = result.replace(orig, repl, 1)
        else:
            logger.warning("Hunk original text not found verbatim — skipping: %s…", orig[:60])
    return result


def _build_pr_body(issue_number: int, fix_proposal: dict, diagnosis: dict) -> str:
    rc   = (diagnosis.get("root_cause") or {})
    comp = (diagnosis.get("affected_component") or {})
    fp_conf = fix_proposal.get("confidence", 0)
    auto    = fix_proposal.get("auto_merge_eligible", False)

    lines = [
        f"Closes #{issue_number}",
        "",
        "## What changed",
        "",
    ]
    for hunk in (fix_proposal.get("diff") or []):
        if hunk.get("explanation"):
            lines += [f"- **`{hunk['file_path']}`**: {hunk['explanation']}"]

    lines += [
        "",
        "## Root cause",
        "",
        f"**Classification:** `{rc.get('classification','')}`  ",
        f"**Location:** `{comp.get('file_path','')}:{comp.get('line_number','')}` — `{comp.get('function_name','')}()`",
        "",
        f"**Fix confidence:** {round(fp_conf * 100)}%  ",
        f"**Auto-merge eligible:** {'✅ Yes' if auto else '❌ No — manual review required'}",
        "",
        "---",
        "_Generated by the [Ship Happens](https://github.com/adityap99/ship-happens-demo) autonomous repair pipeline._",
    ]
    return "\n".join(lines)


async def create_fix_pr(
    failure_id: str,
    issue_number: int,
    fix_proposal: dict,
    diagnosis: dict,
) -> dict[str, Any]:
    """
    For each diff hunk, fetch the current file from main, apply the replacement,
    commit it on a new branch, then open a PR referencing the issue.
    Returns {branch, url}.
    """

    def _create():
        repo   = _get_repo()
        branch = f"fix/ship-happens-{failure_id[:8]}"
        hunks  = fix_proposal.get("diff") or []

        if not hunks:
            raise ValueError("fix_proposal has no diff hunks — cannot create PR")

        # ── Create branch off main ──────────────────────────────────────────
        main_ref = repo.get_git_ref("heads/main")
        main_sha = main_ref.object.sha
        try:
            repo.create_git_ref(f"refs/heads/{branch}", main_sha)
            logger.info("Created branch %s at %s", branch, main_sha[:7])
        except GithubException as exc:
            if exc.status == 422:   # already exists — re-use
                logger.info("Branch %s already exists, reusing", branch)
            else:
                raise

        # ── Apply and commit each changed file ──────────────────────────────
        # Group hunks by file
        by_file: dict[str, list[dict]] = {}
        for h in hunks:
            by_file.setdefault(h["file_path"], []).append(h)

        for file_path, file_hunks in by_file.items():
            try:
                contents = repo.get_contents(file_path, ref=branch)
            except GithubException:
                logger.warning("File %s not found in repo — skipping hunk", file_path)
                continue

            original_text = contents.decoded_content.decode("utf-8")
            patched_text  = _apply_diff_to_content(original_text, file_hunks)

            if patched_text == original_text:
                logger.warning("No change applied for %s — diff may not match", file_path)
                continue

            repo.update_file(
                path=file_path,
                message=f"fix: autonomous patch for issue #{issue_number} ({file_path})",
                content=patched_text,
                sha=contents.sha,
                branch=branch,
            )
            logger.info("Committed patch to %s on branch %s", file_path, branch)

        # ── Open PR ─────────────────────────────────────────────────────────
        title = f"[Ship Happens] Auto-fix for issue #{issue_number}"
        body  = _build_pr_body(issue_number, fix_proposal, diagnosis)
        pr = repo.create_pull(
            title=title,
            body=body,
            head=branch,
            base="main",
            draft=False,
        )
        logger.info("GitHub PR created: #%d  %s", pr.number, pr.html_url)
        return {"branch": branch, "url": pr.html_url, "number": pr.number}

    return await asyncio.to_thread(_create)
