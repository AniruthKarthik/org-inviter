"""Durable GitHub Issue state tracking, queue ordering, and turn coordination."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import re
import time
from typing import Any, Callable, Mapping

from src.configuration import AppConfig, VALID_JOIN_MODES
from src.github_client import GitHubClient, TransientGitHubError

logger = logging.getLogger("org_inviter.queue")

_STATE_RE = re.compile(r"<!--\s*org-invite-state:\s*(\{.*?\})\s*-->")
TEMPLATE_CONFIRMATION_LINE = (
    "- [x] i would like to request an invitation to join the organization."
)
VALID_STATUSES = (
    "pending",
    "awaiting_approval",
    "blocked_off",
    "inviting",
    "retry_wait",
    "invited",
    "already_member",
    "already_pending",
    "permanent_error",
)


def utc_now_iso(now: float | None = None) -> str:
    ts = time.time() if now is None else now
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_timestamp(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


@dataclass
class IssueState:
    """Structured durable state persisted in trusted bot issue comments."""

    author_id: int
    origin_mode: str
    status: str
    attempts: int = 0
    next_retry_at: str | None = None
    last_error_code: str | None = None
    released: bool = False
    updated_at: str = ""
    version: int = 1
    state_comment_id: int | None = None

    def to_payload(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("state_comment_id", None)
        return data


@dataclass(frozen=True)
class QueuedRequest:
    """An eligible open issue paired with its parsed durable state."""

    issue: dict[str, Any]
    state: IssueState | None

    @property
    def number(self) -> int:
        return int(self.issue["number"])

    @property
    def created_at(self) -> str:
        return str(self.issue.get("created_at") or "")


def is_issue_eligible_for_intake(
    issue: Mapping[str, Any], intake_mode: str
) -> bool:
    """Check whether an issue is an eligible open non-PR membership request."""
    if "pull_request" in issue:
        return False
    if issue.get("state") != "open":
        return False
    user = issue.get("user")
    if not isinstance(user, Mapping) or user.get("type") != "User":
        return False
    if intake_mode == "ALL":
        return True
    if intake_mode == "TEMPLATE":
        body = issue.get("body")
        if not isinstance(body, str):
            return False
        lines = {line.strip().lower() for line in body.splitlines()}
        return TEMPLATE_CONFIRMATION_LINE in lines
    return False


def is_trusted_state_comment(
    comment: Mapping[str, Any], *, app_id: int | None = None
) -> bool:
    """Accept state markers only from github-actions[bot] or the configured GitHub App."""
    user = comment.get("user")
    if not isinstance(user, Mapping) or user.get("type") != "Bot":
        return False
    login = user.get("login")
    if login == "github-actions[bot]":
        return True
    if app_id is None:
        return False
    via_app = comment.get("performed_via_github_app")
    if isinstance(via_app, Mapping):
        via_id = via_app.get("id")
        if isinstance(via_id, int) and not isinstance(via_id, bool):
            return via_id == app_id
    return False


def _validate_state_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    author_id = raw.get("author_id")
    origin_mode = raw.get("origin_mode")
    status = raw.get("status")
    attempts = raw.get("attempts", 0)
    if (
        not isinstance(author_id, int)
        or isinstance(author_id, bool)
        or author_id <= 0
    ):
        return None
    if origin_mode not in VALID_JOIN_MODES:
        return None
    if status not in VALID_STATUSES:
        return None
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
        return None
    return raw


def parse_issue_state(
    comments: list[dict[str, Any]], *, app_id: int | None = None
) -> IssueState | None:
    """Parse latest trusted state while anchoring immutable initial origin_mode."""
    earliest_origin: str | None = None
    latest_state: IssueState | None = None
    released_seen = False

    ordered = sorted(
        comments,
        key=lambda c: (str(c.get("created_at") or ""), int(c.get("id") or 0)),
    )
    for comment in ordered:
        if not is_trusted_state_comment(comment, app_id=app_id):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        match = _STATE_RE.search(body)
        if not match:
            continue
        try:
            raw = json.loads(match.group(1))
        except ValueError:
            continue
        valid = _validate_state_dict(raw)
        if valid is None:
            continue

        if earliest_origin is None:
            earliest_origin = valid["origin_mode"]
        if bool(valid.get("released")):
            released_seen = True

        effective_origin = (
            valid["origin_mode"] if released_seen else earliest_origin
        )
        latest_state = IssueState(
            author_id=int(valid["author_id"]),
            origin_mode=effective_origin,
            status=str(valid["status"]),
            attempts=int(valid.get("attempts", 0)),
            next_retry_at=valid.get("next_retry_at"),
            last_error_code=valid.get("last_error_code"),
            released=released_seen,
            updated_at=str(valid.get("updated_at") or ""),
            version=int(valid.get("version", 1)),
            state_comment_id=int(comment["id"]) if "id" in comment else None,
        )
    return latest_state


def format_state_comment(message: str, state: IssueState) -> str:
    """Format a user-facing comment with an embedded JSON state marker."""
    compact = json.dumps(state.to_payload(), separators=(",", ":"), sort_keys=True)
    return f"{message.rstrip()}\n\n<!-- org-invite-state: {compact} -->"


def _comment_owned_by_actor(
    comment: Mapping[str, Any], *, actor: str, app_id: int | None
) -> bool:
    user = comment.get("user") or {}
    if actor == "github_actions":
        return user.get("login") == "github-actions[bot]"
    if actor == "app":
        via_app = comment.get("performed_via_github_app") or {}
        if app_id is not None and via_app.get("id") == app_id:
            return True
    return False


def persist_issue_state(
    client: GitHubClient,
    owner: str,
    repo: str,
    issue_number: int,
    message: str,
    state: IssueState,
    *,
    comments: list[dict[str, Any]] | None = None,
    actor: str = "app",
    app_id: int | None = None,
) -> IssueState:
    """Create or update the durable state comment for an issue."""
    body = format_state_comment(message, state)
    target_comment_id: int | None = None

    if comments is not None:
        ordered = sorted(
            comments,
            key=lambda c: (str(c.get("created_at") or ""), int(c.get("id") or 0)),
        )
        for comment in reversed(ordered):
            c_user = comment.get("user")
            is_bot_state = (
                isinstance(c_user, Mapping)
                and c_user.get("type") == "Bot"
                and isinstance(comment.get("body"), str)
                and bool(_STATE_RE.search(comment["body"]))
            )
            if is_bot_state:
                if (
                    is_trusted_state_comment(comment, app_id=app_id)
                    and _comment_owned_by_actor(comment, actor=actor, app_id=app_id)
                ):
                    target_comment_id = int(comment["id"])
                # Stop at the newest bot state comment so we never patch a
                # shadowed older comment behind a newer one from another bot/app.
                break

    if target_comment_id is not None:
        updated = client.update_issue_comment(owner, repo, target_comment_id, body)
        state.state_comment_id = int(updated.get("id") or target_comment_id)
    else:
        created = client.create_issue_comment(owner, repo, issue_number, body)
        if "id" in created:
            state.state_comment_id = int(created["id"])
    return state


def discover_open_requests(
    client: GitHubClient,
    config: AppConfig,
    *,
    app_id: int | None = None,
) -> list[QueuedRequest]:
    """Discover open eligible requests in oldest-first (FIFO) creation order."""
    raw_issues = client.list_open_issues(config.repo_owner, config.repo_name)
    eligible = [
        issue
        for issue in raw_issues
        if is_issue_eligible_for_intake(issue, config.intake_mode)
    ]
    eligible.sort(key=lambda i: (str(i.get("created_at") or ""), int(i["number"])))

    queued: list[QueuedRequest] = []
    for issue in eligible:
        comments = client.list_issue_comments(
            config.repo_owner, config.repo_name, int(issue["number"])
        )
        state = parse_issue_state(comments, app_id=app_id)
        queued.append(QueuedRequest(issue=issue, state=state))
    return queued


def is_retry_ready(state: IssueState | None, *, now: float | None = None) -> bool:
    """Return True if request is not blocked in backoff cooldown."""
    if state is None or not state.next_retry_at:
        return True
    target = parse_iso_timestamp(state.next_retry_at)
    if target is None:
        return True
    current = time.time() if now is None else now
    return current >= target


def acquire_worker_turn(
    actions_client: GitHubClient,
    owner: str,
    repo: str,
    *,
    current_run_id: int | None,
    lock_stale_seconds: int = 600,
    max_wait_seconds: float = 120.0,
    poll_interval_seconds: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.time,
) -> None:
    """Serialize active invitation executions across AUTO and MANUAL workflows.

    GitHub Actions concurrency groups isolate runs within one group, not across
    per-issue manual approval runs and the auto worker. Checking active
    in_progress runs provides best-effort cross-workflow serialization with
    stale-run recovery.
    """
    if current_run_id is None:
        return

    deadline = time_fn() + max_wait_seconds
    workflows = ("invitation-worker.yml", "manual-approval.yml")

    while True:
        now = time_fn()
        active_runs: list[tuple[float, int]] = []
        current_ts: float | None = None

        for wf in workflows:
            runs = actions_client.list_workflow_runs(
                owner, repo, wf, status="in_progress", per_page=100, max_pages=2
            )
            for run in runs:
                run_id = run.get("id")
                if not isinstance(run_id, int):
                    continue
                activity_ts = parse_iso_timestamp(
                    run.get("updated_at")
                    or run.get("run_started_at")
                    or run.get("created_at")
                )
                if run_id == current_run_id:
                    current_ts = activity_ts if activity_ts is not None else now
                    continue
                if activity_ts is not None and (now - activity_ts) > lock_stale_seconds:
                    logger.warning(
                        "Ignoring stale in_progress run %s (age %.0fs > %ss)",
                        run_id,
                        now - activity_ts,
                        lock_stale_seconds,
                    )
                    continue
                peer_ts = activity_ts if activity_ts is not None else now
                active_runs.append((peer_ts, run_id))

        effective_current_ts = current_ts if current_ts is not None else now
        blocking_runs = [
            rid
            for peer_ts, rid in active_runs
            if (peer_ts, rid) < (effective_current_ts, current_run_id)
        ]

        if not blocking_runs:
            return

        remaining = deadline - now
        if remaining <= 0:
            raise TransientGitHubError(
                "Timed out waiting for active peer invitation run to finish",
                error_code="worker_lock_busy",
                retry_after=poll_interval_seconds,
            )

        wait_for = min(poll_interval_seconds, remaining)
        logger.info(
            "Waiting %.1fs for active peer invitation runs %s",
            wait_for,
            sorted(blocking_runs),
        )
        sleep_fn(wait_for)
