"""Scheduled and on-demand queue reconciliation for crash/miss recovery."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from src.configuration import AppConfig
from src.github_client import GitHubClient
from src.identity import IdentityResolutionError, resolve_issue_author
from src.intake import extract_issue_number_from_manual_run
from src.queue import (
    IssueState,
    discover_open_requests,
    is_retry_ready,
    parse_iso_timestamp,
    persist_issue_state,
    utc_now_iso,
)

logger = logging.getLogger("org_inviter.reconciliation")


def _latest_manual_runs_by_issue(
    runs: list[dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    latest: dict[int, dict[str, Any]] = {}
    for run in runs:
        issue_num = extract_issue_number_from_manual_run(run)
        if issue_num is None:
            continue
        prev = latest.get(issue_num)
        if prev is None:
            latest[issue_num] = run
            continue
        prev_key = (str(prev.get("created_at") or ""), int(prev.get("id") or 0))
        cur_key = (str(run.get("created_at") or ""), int(run.get("id") or 0))
        if cur_key > prev_key:
            latest[issue_num] = run
    return latest


def _was_run_rejected(
    client: GitHubClient, owner: str, repo: str, run: dict[str, Any]
) -> bool:
    if run.get("status") != "completed":
        return False
    run_id = run.get("id")
    if not isinstance(run_id, int):
        return False
    approvals = client.get_run_approvals(owner, repo, run_id)
    return any(item.get("state") == "rejected" for item in approvals)


def reconcile_queue(
    client: GitHubClient,
    config: AppConfig,
    *,
    ref: str = "main",
    time_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Inspect durable issue records and recover missed, crashed, or superseded work."""
    owner, repo = config.repo_owner, config.repo_name
    requests_list = discover_open_requests(client, config, app_id=config.app_id)
    now = time_fn()
    now_iso = utc_now_iso(now)

    recorded_missing = 0
    dispatched_auto = False
    dispatched_manual: list[int] = []
    skipped_rejected: list[int] = []
    skipped_off_origin: list[int] = []

    if config.join_mode == "OFF":
        for req in requests_list:
            if req.state is None:
                try:
                    user = resolve_issue_author(client, req.issue)
                    author_id = user.user_id
                    login = user.login
                except IdentityResolutionError:
                    continue
                persist_issue_state(
                    client,
                    owner,
                    repo,
                    req.number,
                    (
                        f"Hello @{login}, organization invitations for **{config.organization}** "
                        "are temporarily disabled (`JOIN_MODE=OFF`). Your request has been "
                        "recorded and will stay open."
                    ),
                    IssueState(
                        author_id=author_id,
                        origin_mode="OFF",
                        status="blocked_off",
                        updated_at=now_iso,
                    ),
                    actor="github_actions",
                    app_id=config.app_id,
                )
                recorded_missing += 1
        return {
            "mode": "OFF",
            "open_requests": len(requests_list),
            "recorded_missing": recorded_missing,
            "dispatched_auto": False,
            "dispatched_manual": [],
        }

    if config.join_mode == "AUTO":
        needs_auto_worker = False
        for req in requests_list:
            st = req.state
            if st is None:
                try:
                    user = resolve_issue_author(client, req.issue)
                except IdentityResolutionError:
                    continue
                persist_issue_state(
                    client,
                    owner,
                    repo,
                    req.number,
                    (
                        f"Hello @{user.login}, your request to join **{config.organization}** "
                        "has been recovered by reconciliation and queued for automatic processing."
                    ),
                    IssueState(
                        author_id=user.user_id,
                        origin_mode="AUTO",
                        status="pending",
                        updated_at=now_iso,
                    ),
                    actor="github_actions",
                    app_id=config.app_id,
                )
                recorded_missing += 1
                needs_auto_worker = True
                continue

            if st.origin_mode == "OFF" and not st.released:
                skipped_off_origin.append(req.number)
                continue
            if st.status == "permanent_error":
                continue
            if is_retry_ready(st, now=now):
                needs_auto_worker = True

        if needs_auto_worker:
            client.dispatch_workflow(owner, repo, "invitation-worker.yml", ref=ref)
            dispatched_auto = True

        return {
            "mode": "AUTO",
            "open_requests": len(requests_list),
            "recorded_missing": recorded_missing,
            "dispatched_auto": dispatched_auto,
            "skipped_off_origin": skipped_off_origin,
            "dispatched_manual": [],
        }

    # config.join_mode == "MANUAL"
    runs: list[dict[str, Any]] = []
    for status in ("waiting", "queued", "in_progress"):
        runs.extend(
            client.list_workflow_runs(
                owner, repo, "manual-approval.yml", status=status, per_page=100, max_pages=5
            )
        )
    runs.extend(
        client.list_workflow_runs(
            owner, repo, "manual-approval.yml", status="completed", per_page=100, max_pages=5
        )
    )
    latest_runs = _latest_manual_runs_by_issue(runs)

    for req in requests_list:
        st = req.state
        if st is None:
            try:
                user = resolve_issue_author(client, req.issue)
            except IdentityResolutionError:
                continue
            st = persist_issue_state(
                client,
                owner,
                repo,
                req.number,
                (
                    f"Hello @{user.login}, your request to join **{config.organization}** "
                    "has been recorded and queued for administrator approval."
                ),
                IssueState(
                    author_id=user.user_id,
                    origin_mode="MANUAL",
                    status="awaiting_approval",
                    updated_at=now_iso,
                ),
                actor="github_actions",
                app_id=config.app_id,
            )
            recorded_missing += 1
        else:
            if st.status == "permanent_error":
                continue
            if not is_retry_ready(st, now=now):
                continue

        latest = latest_runs.get(req.number)
        if latest is not None:
            if latest.get("status") in ("waiting", "queued", "in_progress"):
                continue
            if _was_run_rejected(client, owner, repo, latest):
                run_ts = parse_iso_timestamp(
                    latest.get("updated_at") or latest.get("created_at")
                )
                state_ts = parse_iso_timestamp(st.updated_at)
                if run_ts is None or state_ts is None or run_ts >= state_ts:
                    skipped_rejected.append(req.number)
                    continue

        client.dispatch_workflow(
            owner,
            repo,
            "manual-approval.yml",
            ref=ref,
            inputs={"issue_number": str(req.number)},
        )
        dispatched_manual.append(req.number)

    return {
        "mode": "MANUAL",
        "open_requests": len(requests_list),
        "recorded_missing": recorded_missing,
        "dispatched_auto": False,
        "dispatched_manual": dispatched_manual,
        "skipped_rejected": skipped_rejected,
    }

