"""Issue intake handler triggered when a membership request issue is opened."""

from __future__ import annotations

import logging
import re
import time
from typing import Callable

from src.configuration import AppConfig
from src.github_client import GitHubClient, PermanentGitHubError
from src.identity import IdentityResolutionError, resolve_issue_author
from src.queue import (
    IssueState,
    is_issue_eligible_for_intake,
    parse_issue_state,
    persist_issue_state,
    utc_now_iso,
)

logger = logging.getLogger("org_inviter.intake")

_MANUAL_TITLE_RE = re.compile(r"^Manual approval: issue #([1-9][0-9]*)$")


def extract_issue_number_from_manual_run(run: dict) -> int | None:
    """Extract issue number strictly from manual-approval.yml run-name title."""
    for field in ("display_title", "name"):
        val = run.get(field)
        if isinstance(val, str):
            match = _MANUAL_TITLE_RE.match(val.strip())
            if match:
                return int(match.group(1))
    return None


def has_active_manual_run(
    client: GitHubClient, owner: str, repo: str, issue_number: int
) -> bool:
    """Return True if a manual-approval run for issue_number is queued, waiting, or running."""
    for status in ("waiting", "queued", "in_progress"):
        runs = client.list_workflow_runs(
            owner, repo, "manual-approval.yml", status=status, per_page=100, max_pages=5
        )
        for run in runs:
            if extract_issue_number_from_manual_run(run) == issue_number:
                return True
    return False


def handle_intake(
    client: GitHubClient,
    config: AppConfig,
    *,
    issue_number: int,
    ref: str = "main",
    actor: str = "github_actions",
    time_fn: Callable[[], float] = time.time,
) -> str:
    """Record durable request state and route based on current JOIN_MODE."""
    owner, repo = config.repo_owner, config.repo_name
    issue = client.get_issue(owner, repo, issue_number)

    if not is_issue_eligible_for_intake(issue, config.intake_mode):
        logger.info(
            "Issue #%s ignored (state=%s, intake_mode=%s)",
            issue_number,
            issue.get("state"),
            config.intake_mode,
        )
        return "ignored"

    comments = client.list_issue_comments(owner, repo, issue_number)
    existing_state = parse_issue_state(comments, app_id=config.app_id)

    try:
        user = resolve_issue_author(client, issue)
    except IdentityResolutionError as exc:
        logger.warning("Issue #%s author resolution failed: %s", issue_number, exc.error_code)
        author_id = (issue.get("user") or {}).get("id")
        safe_id = int(author_id) if isinstance(author_id, int) and author_id > 0 else 1
        state = IssueState(
            author_id=safe_id,
            origin_mode=existing_state.origin_mode if existing_state else config.join_mode,
            status="permanent_error",
            attempts=0,
            last_error_code=exc.error_code,
            released=existing_state.released if existing_state else False,
            updated_at=utc_now_iso(time_fn()),
        )
        persist_issue_state(
            client,
            owner,
            repo,
            issue_number,
            (
                "Unable to process this membership request because the requesting GitHub "
                "account could not be verified as an active standard user account."
            ),
            state,
            comments=comments,
            actor=actor,
            app_id=config.app_id,
        )
        return "permanent_error"

    origin_mode = (
        existing_state.origin_mode if existing_state is not None else config.join_mode
    )
    released = existing_state.released if existing_state is not None else False
    now_iso = utc_now_iso(time_fn())

    if config.join_mode == "OFF":
        state = IssueState(
            author_id=user.user_id,
            origin_mode=origin_mode,
            status="blocked_off",
            attempts=existing_state.attempts if existing_state else 0,
            released=released,
            updated_at=now_iso,
        )
        persist_issue_state(
            client,
            owner,
            repo,
            issue_number,
            (
                f"Hello @{user.login}, organization invitations for **{config.organization}** "
                "are temporarily disabled (`JOIN_MODE=OFF`). Your request has been recorded "
                "and will stay open until an administrator releases it."
            ),
            state,
            comments=comments,
            actor=actor,
            app_id=config.app_id,
        )
        return "blocked_off"

    if config.join_mode == "AUTO":
        if origin_mode == "OFF" and not released:
            state = IssueState(
                author_id=user.user_id,
                origin_mode="OFF",
                status="blocked_off",
                attempts=existing_state.attempts if existing_state else 0,
                released=False,
                updated_at=now_iso,
            )
            persist_issue_state(
                client,
                owner,
                repo,
                issue_number,
                (
                    f"Hello @{user.login}, this request was originally created while "
                    "invitations were disabled (`JOIN_MODE=OFF`). It remains open and requires "
                    "explicit administrator approval before an invitation can be sent."
                ),
                state,
                comments=comments,
                actor=actor,
                app_id=config.app_id,
            )
            return "blocked_off"

        state = IssueState(
            author_id=user.user_id,
            origin_mode=origin_mode,
            status="pending",
            attempts=existing_state.attempts if existing_state else 0,
            released=released,
            updated_at=now_iso,
        )
        persist_issue_state(
            client,
            owner,
            repo,
            issue_number,
            (
                f"Hello @{user.login}, your request to join **{config.organization}** "
                "has been recorded and queued for automatic processing."
            ),
            state,
            comments=comments,
            actor=actor,
            app_id=config.app_id,
        )
        try:
            client.dispatch_workflow(owner, repo, "invitation-worker.yml", ref=ref)
        except PermanentGitHubError as exc:
            logger.error("Failed to dispatch invitation-worker.yml: %s", exc.error_code)
            raise
        return "dispatched_auto"

    # config.join_mode == "MANUAL"
    state = IssueState(
        author_id=user.user_id,
        origin_mode=origin_mode,
        status="awaiting_approval",
        attempts=existing_state.attempts if existing_state else 0,
        released=released,
        updated_at=now_iso,
    )
    persist_issue_state(
        client,
        owner,
        repo,
        issue_number,
        (
            f"Hello @{user.login}, your request to join **{config.organization}** "
            "has been recorded and is waiting for administrator approval."
        ),
        state,
        comments=comments,
        actor=actor,
        app_id=config.app_id,
    )
    if not has_active_manual_run(client, owner, repo, issue_number):
        client.dispatch_workflow(
            owner,
            repo,
            "manual-approval.yml",
            ref=ref,
            inputs={"issue_number": str(issue_number)},
        )
    return "dispatched_manual"

