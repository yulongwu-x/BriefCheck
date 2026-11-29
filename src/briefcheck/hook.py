"""Claude Code Stop hook for deterministic diff citation self-correction."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Literal, TextIO

from .diff import parse_unified_diff
from .packer import run_git_diff, run_git_staged_diff
from .report import extract_citations
from .verifier import _FENCE_RE, verify_citations

DiffMode = Literal["auto", "working", "staged", "branch"]


def _extract_last_assistant_from_transcript(transcript_path: str) -> str:
    """Fallback reader for Claude Code JSONL transcripts when last_assistant_message is absent."""
    path = Path(transcript_path)
    if not path.is_file():
        return ""
    last_text = ""
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        msg = entry.get("message")
        role = entry.get("role") or (msg.get("role") if isinstance(msg, dict) else None)
        if entry.get("type") != "assistant" and role != "assistant":
            continue
        content = msg.get("content") if isinstance(msg, dict) else entry.get("content")
        if isinstance(content, str) and content.strip():
            last_text = content
        elif isinstance(content, list):
            parts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ]
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                last_text = joined
    return last_text


def _has_any_citation(text: str) -> bool:
    """Return True if non-fenced lines in `text` contain at least one citation candidate."""
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        stripped = line.strip()
        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped == marker:
                in_fence = False
            continue
        if in_fence:
            continue
        if extract_citations(line):
            return True
    return False


def _run_git_raw(args: list[str], cwd: Path | None) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (FileNotFoundError, OSError):
        return 1, ""
    return proc.returncode, proc.stdout


def _resolve_hook_diff(
    *,
    diff_mode: DiffMode,
    git_base: str | None,
    git_head: str,
    cwd: Path | None,
) -> tuple[str, str | None]:
    """Collect the active repository diff for hook verification, returning ('', None) if unavailable."""
    if diff_mode == "staged":
        try:
            return run_git_staged_diff(cwd=cwd)
        except Exception:
            return "", None

    if diff_mode == "branch" or git_base:
        candidates = [git_base] if git_base else ["origin/main", "main", "origin/master", "master"]
        for base_ref in candidates:
            if not base_ref:
                continue
            try:
                diff_text, rev = run_git_diff(base_ref, git_head, cwd=cwd)
                if diff_text.strip():
                    return diff_text, rev
            except Exception:
                continue
        return "", None

    # `working` or `auto`: check combined staged + unstaged edits against HEAD first.
    code, head_diff = _run_git_raw(["diff", "--no-color", "--no-ext-diff", "HEAD"], cwd)
    if code == 0 and head_diff.strip():
        rev_code, rev_out = _run_git_raw(["rev-parse", "HEAD"], cwd)
        rev = rev_out.strip().lower() if rev_code == 0 and rev_out.strip() else None
        return head_diff, rev

    # Handle repositories with staged changes before the initial commit (or fallback unstaged diff).
    code_cached, cached_diff = _run_git_raw(["diff", "--no-color", "--no-ext-diff", "--cached"], cwd)
    if code_cached == 0 and cached_diff.strip():
        return cached_diff, None

    if diff_mode == "working":
        code_wt, wt_diff = _run_git_raw(["diff", "--no-color", "--no-ext-diff"], cwd)
        return (wt_diff, None) if code_wt == 0 else ("", None)

    # `auto` fallback on a clean working tree: verify against the latest commit (`HEAD~1...HEAD`).
    code_last, last_diff = _run_git_raw(["diff", "--no-color", "--no-ext-diff", "HEAD~1...HEAD"], cwd)
    if code_last == 0 and last_diff.strip():
        rev_code, rev_out = _run_git_raw(["rev-parse", "HEAD"], cwd)
        rev = rev_out.strip().lower() if rev_code == 0 and rev_out.strip() else None
        return last_diff, rev

    return "", None


def build_claude_settings_snippet(
    *,
    diff_mode: DiffMode = "auto",
    git_base: str | None = None,
    strict_external_files: bool = False,
) -> dict[str, Any]:
    """Return a ready-to-merge `.claude/settings.json` hooks configuration object."""
    cmd_parts = ["briefcheck", "hook", "claude-stop"]
    if diff_mode != "auto":
        cmd_parts.extend(["--diff-mode", diff_mode])
    if git_base:
        cmd_parts.extend(["--git-base", git_base])
    if strict_external_files:
        cmd_parts.append("--strict-external-files")
    return {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": " ".join(cmd_parts),
                        }
                    ]
                }
            ]
        }
    }


def run_claude_stop_hook(
    *,
    diff_mode: DiffMode = "auto",
    git_base: str | None = None,
    git_head: str = "HEAD",
    repo_dir: str | None = None,
    strict_external_files: bool = False,
    strict_warnings: bool = False,
    in_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
) -> int:
    """Execute the Claude Code `Stop` hook protocol.

    Returns:
        0 when the assistant response passes verification (or has nothing to check / loop-guarded).
        2 when invalid diff citations are detected, with actionable repair instructions on stderr.
    """
    reader = in_stream if in_stream is not None else sys.stdin
    writer = err_stream if err_stream is not None else sys.stderr

    raw = reader.read()
    if not raw or not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0

    # Official Claude Code Stop-hook loop guard: never block twice in a row.
    if payload.get("stop_hook_active"):
        return 0

    message = payload.get("last_assistant_message")
    if not isinstance(message, str) or not message.strip():
        transcript_path = payload.get("transcript_path")
        if isinstance(transcript_path, str) and transcript_path.strip():
            message = _extract_last_assistant_from_transcript(transcript_path)
        else:
            return 0

    if not message.strip() or not _has_any_citation(message):
        return 0

    effective_cwd: Path | None = None
    if repo_dir:
        effective_cwd = Path(repo_dir)
    elif isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
        effective_cwd = Path(payload["cwd"])

    diff_text, revision = _resolve_hook_diff(
        diff_mode=diff_mode,
        git_base=git_base,
        git_head=git_head,
        cwd=effective_cwd,
    )
    if not diff_text.strip():
        return 0

    parsed = parse_unified_diff(diff_text)
    if not parsed.files:
        return 0

    result = verify_citations(
        message,
        parsed,
        revision=revision,
        allow_external_files=not strict_external_files,
        require_citations=False,
    )
    if result.is_valid(strict_warnings=strict_warnings):
        return 0

    blocking = list(result.errors)
    if strict_warnings:
        blocking.extend(result.warnings)

    lines = [
        "BriefCheck Stop Hook: Your response contains invalid diff line citations. "
        "Fix them before finishing:",
    ]
    for finding in blocking:
        loc_parts = []
        if finding.line is not None:
            loc_parts.append(f"line {finding.line}")
        if finding.citation:
            loc_parts.append(finding.citation)
        loc = f" ({', '.join(loc_parts)})" if loc_parts else ""
        lines.append(f"  - [{finding.code}]{loc} {finding.message}")
    lines.append(
        "Re-check the diff (or call `briefcheck_annotate_diff`) and update your citations "
        "to valid visible base/new line numbers."
    )
    writer.write("\n".join(lines) + "\n")
    writer.flush()
    return 2
