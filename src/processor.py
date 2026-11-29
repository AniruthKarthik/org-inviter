"""Invitation queue processor for AUTO and MANUAL modes."""

from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable

from src.configuration import AppConfig, ConfigurationError, parse_join_mode
from src.github_client import (
    GitHubClient,
    PermanentGitHubError,
    TransientGitHubError,
)
from src.identity import IdentityResolutionError, ResolvedUser, resolve_issue_author
from src.invitations import InvitationOutcome, ModeAbortedError, execute_invitation
from src.queue import (
    IssueState,
    acquire_worker_turn,
    discover_open_requests,
    is_issue_eligible_for_intake,
    is_retry_ready,
    parse_issue_state,
    persist_issue_state,
    utc_now_iso,
)

logger = logging.getLogger("org_inviter.processor")


def read_live_join_mode(client: GitHubClient, config: AppConfig) -> str:
    """Dynamically fetch JOIN_MODE from GitHub Variables API if accessible.

    Falls back to job-start JOIN_MODE only on HTTP 403 (when the GitHub App
    lacks optional Variables: Read-only permission). A 404 or invalid value
    fails closed.
    """
    live = client.get_repo_variable(config.repo_owner, config.repo_name, "JOIN_MODE")
    if live is None:
        logger.warning(
            "Variables API returned 403; using job-start JOIN_MODE=%s",
            config.join_mode,
        )
        return parse_join_mode(config.join_mode)
    return parse_join_mode(live)


def _outcome_comment(outcome: InvitationOutcome, org: str) -> str:
    login = outcome.user.login
    if outcome.result == "invited":
        return (
            f"Hello @{login}, an invitation to join the **{org}** GitHub organization "
            "has been sent to your account. Please check your GitHub notifications or "
            "email to accept it."
        )
    if outcome.result == "already_member":
        return (
            f"Hello @{login}, your account is already an active member of the "
            f"**{org}** GitHub organization. Closing this request."
        )
    return (
        f"Hello @{login}, your account already has a pending invitation to join the "
        f"**{org}** GitHub organization. Please check your GitHub notifications or "
        "email to accept it."
    )


def _safe_permanent_error_comment(error_code: str) -> str:
    if error_code in (
        "invalid_author",
        "non_user_author",
        "author_not_found",
        "author_id_mismatch",
    ):
        return (
            "Unable to process this request because the requesting GitHub account "
            "could not be verified as an active standard user account."
        )
    if error_code in ("forbidden", "unauthorized", "not_found"):
        return (
            "Unable to process this request due to an organization integration "
            "configuration or permission issue. An administrator can inspect the workflow logs."
        )
    if error_code == "validation_failed":
        return (
            "Unable to send the organization invitation because GitHub rejected the "
            "request (for example, account restrictions or organization limits). "
            "An administrator can inspect the workflow logs."
        )
    return (
        "Unable to process this membership request due to a permanent error. "
        "An administrator can inspect the workflow logs."
    )


def _persist_issue_comment(
    app_client: GitHubClient,
    actions_client: GitHubClient,
    config: AppConfig,
    issue_number: int,
    message: str,
    state: IssueState,
    *,
    comments: list[dict[str, Any]],
) -> IssueState:
    """Persist durable state as github-actions[bot] when permitted, else as App."""
    owner, repo = config.repo_owner, config.repo_name
    try:
        return persist_issue_state(
            actions_client,
            owner,
            repo,
            issue_number,
            message,
            state,
            comments=comments,
            actor="github_actions",
            app_id=config.app_id,
        )
    except PermanentGitHubError as exc:
        if exc.status_code != 403:
            raise
        return persist_issue_state(
            app_client,
            owner,
            repo,
            issue_number,
            message,
            state,
            comments=comments,
            actor="app",
            app_id=config.app_id,
        )


def _close_issue_safe(
    app_client: GitHubClient,
    actions_client: GitHubClient,
    owner: str,
    repo: str,
    issue_number: int,
) -> None:
    try:
        actions_client.close_issue(owner, repo, issue_number, state_reason="completed")
    except PermanentGitHubError as exc:
        if exc.status_code != 403:
            raise
        app_client.close_issue(owner, repo, issue_number, state_reason="completed")


def _process_single_issue(
    app_client: GitHubClient,
    actions_client: GitHubClient,
    config: AppConfig,
    *,
    issue_number: int,
    allowed_modes: tuple[str, ...],
    mark_released: bool,
    time_fn: Callable[[], float] = time.time,
    rng: Callable[[float, float], float] = random.uniform,
) -> str:
    owner, repo = config.repo_owner, config.repo_name
    issue = app_client.get_issue(owner, repo, issue_number)
    if issue.get("state") != "open":
        logger.info("Issue #%s is already closed; skipping", issue_number)
        return "already_closed"
    if not is_issue_eligible_for_intake(issue, config.intake_mode):
        logger.info("Issue #%s is not eligible under INTAKE_MODE=%s", issue_number, config.intake_mode)
        return "ineligible"

    comments = app_client.list_issue_comments(owner, repo, issue_number)
    existing_state = parse_issue_state(comments, app_id=config.app_id)
    origin_mode = (
        existing_state.origin_mode if existing_state is not None else config.join_mode
    )
    released = mark_released or (existing_state.released if existing_state else False)

    try:
        user = resolve_issue_author(app_client, issue)
    except IdentityResolutionError as exc:
        logger.error("Issue #%s identity resolution error: %s", issue_number, exc.error_code)
        raw_id = (issue.get("user") or {}).get("id")
        safe_id = int(raw_id) if isinstance(raw_id, int) and raw_id > 0 else 1
        state = IssueState(
            author_id=safe_id,
            origin_mode=origin_mode,
            status="permanent_error",
            attempts=existing_state.attempts if existing_state else 0,
            last_error_code=exc.error_code,
            released=released,
            updated_at=utc_now_iso(time_fn()),
        )
        _persist_issue_comment(
            app_client,
            actions_client,
            config,
            issue_number,
            _safe_permanent_error_comment(exc.error_code),
            state,
            comments=comments,
        )
        return "permanent_error"

    def _check_mode() -> str:
        return read_live_join_mode(app_client, config)

    try:
        outcome = execute_invitation(
            app_client,
            config.organization,
            user,
            check_mode_fn=_check_mode,
            allowed_modes=allowed_modes,
        )
    except ModeAbortedError as exc:
        logger.info("Issue #%s aborted due to live JOIN_MODE=%s", issue_number, exc.current_mode)
        if exc.current_mode == "OFF":
            state = IssueState(
                author_id=user.user_id,
                origin_mode=origin_mode,
                status="blocked_off",
                attempts=existing_state.attempts if existing_state else 0,
                released=released,
                updated_at=utc_now_iso(time_fn()),
            )
            _persist_issue_comment(
                app_client,
                actions_client,
                config,
                issue_number,
                (
                    f"Hello @{user.login}, organization invitations for **{config.organization}** "
                    "are currently disabled (`JOIN_MODE=OFF`). Your request remains open."
                ),
                state,
                comments=comments,
            )
        return "aborted_mode"
    except TransientGitHubError as exc:
        now = time_fn()
        attempts = (existing_state.attempts if existing_state else 0) + 1
        if attempts >= config.max_retries:
            logger.error(
                "Issue #%s reached MAX_RETRIES=%s (%s)",
                issue_number,
                config.max_retries,
                exc.error_code,
            )
            state = IssueState(
                author_id=user.user_id,
                origin_mode=origin_mode,
                status="permanent_error",
                attempts=attempts,
                last_error_code=exc.error_code,
                released=released,
                updated_at=utc_now_iso(now),
            )
            _persist_issue_comment(
                app_client,
                actions_client,
                config,
                issue_number,
                (
                    "Unable to complete this request after multiple retry attempts due to "
                    "repeated GitHub API or rate-limit errors. An administrator can inspect "
                    "the workflow logs."
                ),
                state,
                comments=comments,
            )
            return "permanent_error"

        exp_delay = min(3600.0, 30.0 * (2 ** (attempts - 1))) + rng(0.0, 10.0)
        delay = max(exc.retry_after or 0.0, exp_delay)
        next_retry = utc_now_iso(now + delay)
        logger.warning(
            "Issue #%s transient failure (%s); scheduling retry #%s at %s",
            issue_number,
            exc.error_code,
            attempts,
            next_retry,
        )
        state = IssueState(
            author_id=user.user_id,
            origin_mode=origin_mode,
            status="retry_wait",
            attempts=attempts,
            next_retry_at=next_retry,
            last_error_code=exc.error_code,
            released=released,
            updated_at=utc_now_iso(now),
        )
        _persist_issue_comment(
            app_client,
            actions_client,
            config,
            issue_number,
            (
                "A temporary GitHub service or rate-limit issue occurred while processing "
                "this request. Your issue remains open and will be retried automatically."
            ),
            state,
            comments=comments,
        )
        return "rate_limited" if exc.error_code == "rate_limited" else "retry_wait"
    except (PermanentGitHubError, ConfigurationError) as exc:
        err_code = exc.error_code if isinstance(exc, PermanentGitHubError) else "invalid_config"
        logger.error("Issue #%s permanent failure (%s)", issue_number, err_code)
        state = IssueState(
            author_id=user.user_id,
            origin_mode=origin_mode,
            status="permanent_error",
            attempts=existing_state.attempts if existing_state else 0,
            last_error_code=err_code,
            released=released,
            updated_at=utc_now_iso(time_fn()),
        )
        _persist_issue_comment(
            app_client,
            actions_client,
            config,
            issue_number,
            _safe_permanent_error_comment(err_code),
            state,
            comments=comments,
        )
        return "permanent_error"

    # Verified terminal outcome: persist comment first, then close issue.
    now = time_fn()
    final_state = IssueState(
        author_id=user.user_id,
        origin_mode=origin_mode,
        status=outcome.result,
        attempts=existing_state.attempts if existing_state else 0,
        next_retry_at=None,
        last_error_code=None,
        released=released,
        updated_at=utc_now_iso(now),
    )
    try:
        updated_state = _persist_issue_comment(
            app_client,
            actions_client,
            config,
            issue_number,
            _outcome_comment(outcome, config.organization),
            final_state,
            comments=comments,
        )
        _close_issue_safe(app_client, actions_client, owner, repo, issue_number)
    except TransientGitHubError as exc:
        logger.warning(
            "Issue #%s succeeded (%s) but issue update/close hit transient error (%s); leaving open for recovery",
            issue_number,
            outcome.result,
            exc.error_code,
        )
        return "rate_limited" if exc.error_code == "rate_limited" else "retry_wait"
    except PermanentGitHubError as exc:
        logger.error(
            "Issue #%s succeeded (%s) but issue update/close failed permanently (%s)",
            issue_number,
            outcome.result,
            exc.error_code,
        )
        return "permanent_error"

    del updated_state
    logger.info(
        "Issue #%s completed with outcome=%s for user_id=%s",
        issue_number,
        outcome.result,
        user.user_id,
    )
    return outcome.result


def process_auto_queue(
    app_client: GitHubClient,
    actions_client: GitHubClient,
    config: AppConfig,
    *,
    current_run_id: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.time,
    rng: Callable[[float, float], float] = random.uniform,
) -> dict[str, Any]:
    """Process eligible open requests in oldest-first order when JOIN_MODE=AUTO."""
    live_mode = read_live_join_mode(app_client, config)
    if live_mode != "AUTO":
        logger.info("AUTO worker exiting because live JOIN_MODE=%s", live_mode)
        return {"mode": live_mode, "processed": 0, "results": {}}

    acquire_worker_turn(
        actions_client,
        config.repo_owner,
        config.repo_name,
        current_run_id=current_run_id,
        lock_stale_seconds=config.lock_stale_seconds,
        sleep_fn=sleep_fn,
        time_fn=time_fn,
    )

    requests_list = discover_open_requests(
        app_client, config, app_id=config.app_id
    )
    actionable: list[int] = []
    now = time_fn()
    for req in requests_list:
        st = req.state
        if st is not None:
            if st.origin_mode == "OFF" and not st.released:
                logger.info(
                    "Skipping issue #%s (created during JOIN_MODE=OFF; requires MANUAL release)",
                    req.number,
                )
                continue
            if st.status == "permanent_error":
                continue
            if not is_retry_ready(st, now=now):
                continue
        actionable.append(req.number)

    batch = actionable[: config.queue_batch_size]
    results: dict[int, str] = {}
    for idx, issue_number in enumerate(batch):
        live_mode = read_live_join_mode(app_client, config)
        if live_mode != "AUTO":
            logger.info("Stopping AUTO batch because live JOIN_MODE changed to %s", live_mode)
            break
        outcome = _process_single_issue(
            app_client,
            actions_client,
            config,
            issue_number=issue_number,
            allowed_modes=("AUTO",),
            mark_released=False,
            time_fn=time_fn,
            rng=rng,
        )
        results[issue_number] = outcome
        if outcome == "rate_limited":
            logger.warning("Stopping AUTO batch after rate limit on issue #%s", issue_number)
            break
        if (
            config.invitation_delay_seconds > 0
            and idx + 1 < len(batch)
            and outcome in ("invited", "already_member", "already_pending")
        ):
            sleep_fn(config.invitation_delay_seconds)

    return {"mode": live_mode, "processed": len(results), "results": results}


def validate_manual_request(
    client: GitHubClient, config: AppConfig, *, issue_number: int
) -> dict[str, Any]:
    """Validate an individual manual request before entering environment approval."""
    if config.join_mode == "OFF":
        raise ConfigurationError(
            "Cannot approve or process invitations while JOIN_MODE=OFF"
        )
    owner, repo = config.repo_owner, config.repo_name
    issue = client.get_issue(owner, repo, issue_number)
    if issue.get("state") != "open":
        raise ConfigurationError(f"Issue #{issue_number} is not open")
    if not is_issue_eligible_for_intake(issue, config.intake_mode):
        raise ConfigurationError(
            f"Issue #{issue_number} is not eligible under INTAKE_MODE={config.intake_mode}"
        )
    user = resolve_issue_author(client, issue)
    comments = client.list_issue_comments(owner, repo, issue_number)
    state = parse_issue_state(comments, app_id=config.app_id)
    return {
        "issue_number": issue_number,
        "author_login": user.login,
        "author_id": user.user_id,
        "origin_mode": state.origin_mode if state else config.join_mode,
        "join_mode": config.join_mode,
    }


def process_manual_issue(
    app_client: GitHubClient,
    actions_client: GitHubClient,
    config: AppConfig,
    *,
    issue_number: int,
    current_run_id: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.time,
    rng: Callable[[float, float], float] = random.uniform,
) -> str:
    """Process one explicitly approved manual invitation request."""
    live_mode = read_live_join_mode(app_client, config)
    if live_mode == "OFF":
        logger.info("Manual approval for issue #%s aborted: JOIN_MODE=OFF", issue_number)
        issue = app_client.get_issue(config.repo_owner, config.repo_name, issue_number)
        if issue.get("state") == "open":
            comments = app_client.list_issue_comments(
                config.repo_owner, config.repo_name, issue_number
            )
            existing = parse_issue_state(comments, app_id=config.app_id)
            author_id = (issue.get("user") or {}).get("id")
            safe_id = int(author_id) if isinstance(author_id, int) and author_id > 0 else 1
            _persist_issue_comment(
                app_client,
                actions_client,
                config,
                issue_number,
                (
                    f"Organization invitations for **{config.organization}** are currently "
                    "disabled (`JOIN_MODE=OFF`). No invitation was sent and this issue remains open."
                ),
                IssueState(
                    author_id=existing.author_id if existing else safe_id,
                    origin_mode=existing.origin_mode if existing else "OFF",
                    status="blocked_off",
                    attempts=existing.attempts if existing else 0,
                    released=existing.released if existing else False,
                    updated_at=utc_now_iso(time_fn()),
                ),
                comments=comments,
            )
        return "aborted_off"

    acquire_worker_turn(
        actions_client,
        config.repo_owner,
        config.repo_name,
        current_run_id=current_run_id,
        lock_stale_seconds=config.lock_stale_seconds,
        sleep_fn=sleep_fn,
        time_fn=time_fn,
    )

    return _process_single_issue(
        app_client,
        actions_client,
        config,
        issue_number=issue_number,
        allowed_modes=("MANUAL", "AUTO"),
        mark_released=True,
        time_fn=time_fn,
        rng=rng,
    )
