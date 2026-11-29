"""Run BriefCheck on a GitHub pull request and maintain one review or citation-audit comment."""

from __future__ import annotations

from html import escape
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, cast

from .packer import (
    NoLinkedIssueError,
    PackError,
    PRRef,
    _github_request,
    fetch_github_bundle,
    fetch_github_pr_comments,
    fetch_github_pr_diff,
    parse_pr_ref,
)
from .report import parse_report
from .runner import RunError, nonnegative_int, run_review
from .verifier import FailGate, VerificationResult, verify_citations, verify_report


COMMENT_MARKER = "<!-- briefcheck-review -->"
AUDIT_COMMENT_MARKER = "<!-- briefcheck-audit -->"
_COMMENT_AUTHOR = "github-actions[bot]"
_CELL_ENTITIES = str.maketrans({"[": "&#91;", "]": "&#93;", "|": "&#124;"})
_MENTION_RE = re.compile(r"(?<![\w./`])@(?![\w.@+/-]+:L?\d+)(?=[A-Za-z0-9])")
_AUDIT_EVENTS = {
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "issue_comment",
}


class ActionError(RuntimeError):
    """The workflow event or review could not be processed."""


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    cleaned = raw.strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    raise ActionError(f"Invalid boolean value {raw!r} for {name}.")


def _sanitize_cell(value: str) -> str:
    single_line = " ".join(value.splitlines()).strip()
    return _MENTION_RE.sub("＠", escape(single_line, quote=False).translate(_CELL_ENTITIES))


def _append_workflow_file(variable: str, text: str) -> None:
    if path := os.environ.get(variable):
        with Path(path).open("a", encoding="utf-8") as file:
            file.write(text)


def _skip(reason: str) -> int:
    print(f"BriefCheck skipped. {reason}")
    _append_workflow_file("GITHUB_STEP_SUMMARY", f"### BriefCheck skipped\n\n{reason}\n")
    _append_workflow_file("GITHUB_OUTPUT", "status=skipped\n")
    return 0


def _comment_table(report: str) -> str:
    """Render the verified table without surrounding model text or Markdown links."""
    parsed = parse_report(report)

    def row(values: list[str]) -> str:
        cells = [_sanitize_cell(value) for value in values]
        return "| " + " | ".join(cells) + " |"

    lines = [row(parsed.headers), "| --- | --- | --- | --- |"]
    for item in parsed.rows:
        lines.append(row([item.requirement, item.judgment_raw, item.evidence, item.follow_up]))
    return "\n".join(lines) + "\n"


def _audit_report_markdown(
    revision: str,
    comments_checked: int,
    result: VerificationResult,
    *,
    author_filter: str | None = None,
) -> str:
    """Render a sanitized Markdown summary for `audit-comments` mode."""
    valid = result.is_valid()
    status = "PASS" if valid else "FAIL"
    lines = [
        f"### BriefCheck citation audit for commit `{revision[:12]}`: {status}",
        "",
        (
            f"Comments audited: **{comments_checked}** · "
            f"Citations checked: **{result.citation_count}** · "
            f"Errors: **{len(result.errors)}** · "
            f"Warnings: **{len(result.warnings)}**"
        ),
    ]
    if author_filter:
        lines[-1] += f" · Filter: `{_sanitize_cell(author_filter)}`"
    lines.append("")

    if valid and not result.warnings:
        lines.append(
            f"All {result.citation_count} diff citation(s) match visible base/new hunk lines."
        )
        return "\n".join(lines) + "\n"

    if result.errors:
        lines.extend(["| Code | Citation | Finding |", "| --- | --- | --- |"])
        for finding in result.errors[:25]:
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{_sanitize_cell(finding.code)}`",
                        f"`{_sanitize_cell(finding.citation or '—')}`",
                        _sanitize_cell(finding.message),
                    ]
                )
                + " |"
            )
        if len(result.errors) > 25:
            lines.append("")
            lines.append(f"_Showing first 25 of {len(result.errors)} errors._")

    if result.warnings:
        lines.append("")
        lines.append("**Warnings:**")
        for finding in result.warnings[:10]:
            lines.append(
                f"- `{_sanitize_cell(finding.code)}`: {_sanitize_cell(finding.message)}"
            )

    return "\n".join(lines) + "\n"


def _validate(result: VerificationResult) -> None:
    if not result.is_valid(strict_warnings=True):
        codes = ", ".join(dict.fromkeys(finding.code for finding in result.errors + result.warnings))
        raise ActionError(f"Report verification failed ({codes}).")


def _find_comment(issue_comments: str, token: str, marker: str = COMMENT_MARKER) -> dict[str, Any] | None:
    page = 1
    while True:
        comments = json.loads(
            _github_request(f"{issue_comments}?per_page=100&page={page}", token=token)
        )
        for comment in comments:
            author = (comment.get("user") or {}).get("login")
            body = comment.get("body") or ""
            if (
                author == _COMMENT_AUTHOR
                and body.startswith(marker + "\n")
                and type(comment.get("id")) is int
            ):
                return comment
        if len(comments) < 100:
            return None
        page += 1


def _publish_comment(
    pr: PRRef,
    revision: str,
    body: str,
    api_base: str,
    token: str,
    *,
    marker: str = COMMENT_MARKER,
) -> bool:
    repo_api = f"{api_base}/repos/{pr.owner}/{pr.repo}"
    comments_url = f"{repo_api}/issues/{pr.number}/comments"
    existing = _find_comment(comments_url, token, marker=marker)
    current_pr = json.loads(_github_request(f"{repo_api}/pulls/{pr.number}", token=token))
    if current_pr.get("state") != "open" or (current_pr.get("head") or {}).get("sha") != revision:
        return False

    if existing is None:
        _github_request(comments_url, token=token, method="POST", payload={"body": body})
    elif existing["body"] != body:
        _github_request(
            f"{repo_api}/issues/comments/{existing['id']}",
            token=token,
            method="PATCH",
            payload={"body": body},
        )
    return True


def _run_review_mode(event: dict[str, Any], repository: str) -> int:
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        raise ActionError("Use `mode: review` in a pull_request workflow.")
    pull_request = event.get("pull_request") or {}
    head = pull_request.get("head") or {}
    revision = head.get("sha") or ""
    number = pull_request.get("number")
    if type(number) is not int or number < 1 or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ActionError("The pull_request event must include a PR number and a head SHA.")
    pr = parse_pr_ref(f"{repository}#{number}")
    head_repository = (head.get("repo") or {}).get("full_name") or ""
    if head_repository.casefold() != repository.casefold():
        return _skip("The pull request comes from a fork or its source repository is unavailable.")

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise ActionError("The job must provide its GITHUB_TOKEN to BriefCheck.")
    api_base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    max_retries = nonnegative_int(os.environ.get("BRIEFCHECK_MAX_RETRIES", "1"))
    fail_on = os.environ.get("BRIEFCHECK_FAIL_ON", "none")
    if fail_on not in {"none", "contradicted", "insufficient", "unresolved"}:
        raise ActionError("Use none, contradicted, insufficient, or unresolved for fail-on.")
    issue_value = os.environ.get("BRIEFCHECK_ISSUE_NUMBER", "").strip()
    issue_number = int(issue_value) if issue_value else None
    if issue_number is not None and issue_number < 1:
        raise ActionError("The issue-number input must be a positive integer.")

    # Use the same pack, run, and verify functions as the CLI.
    try:
        bundle = fetch_github_bundle(pr, issue_number=issue_number, token=token, api_base=api_base)
    except NoLinkedIssueError:
        return _skip("Link an Issue in the PR description or set the issue-number input.")
    if bundle.revision != revision:
        return _skip("The PR changed before its review could start.")

    review = run_review(
        bundle,
        api=os.environ.get("BRIEFCHECK_API", "chat"),
        max_retries=max_retries,
        strict_warnings=True,
    )
    _validate(review.verification)
    table = _comment_table(review.report)
    result = verify_report(table, bundle.diff_text, test_log=bundle.test_log_text, revision=revision)
    _validate(result)
    gated = result.gate_triggered(cast(FailGate, fail_on))
    report = f"### BriefCheck review for commit {revision[:12]}\n\n{table}"
    if not _publish_comment(
        pr, revision, f"{COMMENT_MARKER}\n{report}", api_base, token, marker=COMMENT_MARKER
    ):
        return _skip("The PR changed or closed before the report could be posted.")

    _append_workflow_file("GITHUB_STEP_SUMMARY", report)
    status = "blocked" if gated else "reviewed"
    _append_workflow_file("GITHUB_OUTPUT", f"status={status}\n")
    print(f"BriefCheck published the verified report for {revision[:12]}.")
    if gated:
        print(f"Report triggered the {fail_on} merge gate.", file=sys.stderr)
    return 2 if gated else 0


def _run_audit_comments_mode(event: dict[str, Any], repository: str) -> int:
    event_name = os.environ.get("GITHUB_EVENT_NAME") or ""
    if event_name not in _AUDIT_EVENTS:
        raise ActionError(
            "Use `mode: audit-comments` with pull_request, pull_request_review, "
            "pull_request_review_comment, or issue_comment events."
        )

    # Prevent infinite self-triggering when triggered by BriefCheck's own comment.
    trigger_comment = event.get("comment") or event.get("review") or {}
    trigger_body = (trigger_comment.get("body") or "").strip()
    if trigger_body.startswith((COMMENT_MARKER, AUDIT_COMMENT_MARKER)):
        return _skip("Ignoring BriefCheck's own comment.")

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise ActionError("The job must provide its GITHUB_TOKEN to BriefCheck.")
    api_base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

    post_comment = _parse_bool_env("BRIEFCHECK_POST_COMMENT", default=True)
    allow_external = _parse_bool_env("BRIEFCHECK_ALLOW_EXTERNAL_FILES", default=False)
    require_citations = _parse_bool_env("BRIEFCHECK_REQUIRE_CITATIONS", default=False)
    fail_on_invalid = _parse_bool_env("BRIEFCHECK_FAIL_ON_INVALID", default=False)
    author = (os.environ.get("BRIEFCHECK_AUTHOR") or "").strip() or None

    if event_name == "issue_comment":
        issue = event.get("issue") or {}
        if not issue.get("pull_request"):
            return _skip("Event is a plain issue comment, not a pull request.")
        number = issue.get("number")
        if type(number) is not int or number < 1:
            raise ActionError("The issue_comment event must include a PR number.")
        pr = parse_pr_ref(f"{repository}#{number}")
        pr_meta = json.loads(
            _github_request(
                f"{api_base}/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}",
                token=token,
            )
        )
        head = pr_meta.get("head") or {}
        revision = head.get("sha") or ""
        head_repository = (head.get("repo") or {}).get("full_name") or ""
    else:
        pull_request = event.get("pull_request") or {}
        number = pull_request.get("number")
        head = pull_request.get("head") or {}
        revision = head.get("sha") or ""
        head_repository = (head.get("repo") or {}).get("full_name") or ""
        if type(number) is not int or number < 1:
            raise ActionError(f"The {event_name} event must include a PR number.")
        pr = parse_pr_ref(f"{repository}#{number}")

    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ActionError("Could not resolve a 40-character PR head commit SHA.")

    is_fork = head_repository.casefold() != repository.casefold()
    diff_text, diff_rev = fetch_github_pr_diff(pr, token=token, api_base=api_base)
    if diff_rev and diff_rev != revision:
        return _skip("The PR changed before citation audit could complete.")

    review_text, comments_checked = fetch_github_pr_comments(
        pr,
        author=author,
        token=token,
        api_base=api_base,
        allow_empty=True,
    )
    if comments_checked == 0:
        return _skip("No matching PR review comments found to audit.")

    result = verify_citations(
        review_text,
        diff_text,
        revision=revision,
        allow_external_files=allow_external,
        require_citations=require_citations,
    )
    valid = result.is_valid()
    report = _audit_report_markdown(
        revision,
        comments_checked,
        result,
        author_filter=author,
    )

    if post_comment and not is_fork:
        if not _publish_comment(
            pr,
            revision,
            f"{AUDIT_COMMENT_MARKER}\n{report}",
            api_base,
            token,
            marker=AUDIT_COMMENT_MARKER,
        ):
            return _skip("The PR changed or closed before the audit summary could be posted.")

    _append_workflow_file("GITHUB_STEP_SUMMARY", report)
    status = "audited_pass" if valid else "audited_fail"
    _append_workflow_file("GITHUB_OUTPUT", f"status={status}\n")
    print(
        f"BriefCheck audited {comments_checked} comment(s) for {revision[:12]}: "
        f"{'PASS' if valid else 'FAIL'} ({result.citation_count} citations, {len(result.errors)} errors)."
    )
    if not valid and fail_on_invalid:
        print("BriefCheck citation audit found invalid diff citations.", file=sys.stderr)
        return 1
    return 0


def run_action() -> int:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not event_path or not repository:
        raise ActionError("The GitHub Actions event path and repository are required.")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))

    mode = (os.environ.get("BRIEFCHECK_MODE") or "review").strip().lower()
    if mode == "review":
        return _run_review_mode(event, repository)
    if mode == "audit-comments":
        return _run_audit_comments_mode(event, repository)
    raise ActionError(f"Unsupported mode {mode!r}. Use `review` or `audit-comments`.")


def main() -> int:
    try:
        return run_action()
    except (ActionError, PackError, RunError, OSError, ValueError) as exc:
        _append_workflow_file("GITHUB_OUTPUT", "status=error\n")
        message = " ".join(str(exc).splitlines())
        print(f"error: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
