"""GitHub REST API client with error classification, rate-limit handling, and retries."""

from __future__ import annotations

from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import logging
import random
import re
import time
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlparse

import requests

logger = logging.getLogger("org_inviter.github_client")

_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubError(Exception):
    """Base error for GitHub API failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str = "github_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retry_after = retry_after


class TransientGitHubError(GitHubError):
    """Retryable GitHub API or network error."""


class RateLimitExceededError(TransientGitHubError):
    """Primary or secondary GitHub rate-limit error."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str = "rate_limited",
        retry_after: float | None = None,
        reset_at: float | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            error_code=error_code,
            retry_after=retry_after,
        )
        self.reset_at = reset_at


class PermanentGitHubError(GitHubError):
    """Non-retryable GitHub API error."""


@dataclass(frozen=True)
class RetryConfig:
    """Bounds for in-request transient HTTP retries."""

    max_attempts: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 60.0
    jitter_seconds: float = 0.5


def parse_retry_after(
    headers: Mapping[str, str], now: float | None = None
) -> tuple[float | None, float | None]:
    """Extract retry delay and optional reset epoch from Retry-After / X-RateLimit headers."""
    current = time.time() if now is None else now
    lowered = {k.lower(): v for k, v in headers.items()}

    retry_after_raw = lowered.get("retry-after")
    if retry_after_raw is not None:
        text = retry_after_raw.strip()
        try:
            seconds = max(0.0, float(text))
            return seconds, current + seconds
        except ValueError:
            try:
                dt = parsedate_to_datetime(text)
                target = dt.timestamp()
                seconds = max(0.0, target - current)
                return seconds, target
            except (TypeError, ValueError):
                pass

    remaining = lowered.get("x-ratelimit-remaining")
    reset_raw = lowered.get("x-ratelimit-reset")
    if remaining == "0" and reset_raw is not None:
        try:
            reset_epoch = float(reset_raw.strip())
            seconds = max(0.0, reset_epoch - current)
            return seconds, reset_epoch
        except ValueError:
            pass

    return None, None


def _safe_api_message(body: Any) -> str:
    if isinstance(body, dict):
        msg = body.get("message")
        if isinstance(msg, str):
            return msg[:200]
    return ""


def classify_http_error(
    status_code: int,
    headers: Mapping[str, str],
    body: Any = None,
    now: float | None = None,
) -> GitHubError:
    """Classify an HTTP error status into TransientGitHubError or PermanentGitHubError."""
    lowered = {k.lower(): v for k, v in headers.items()}
    retry_after, reset_at = parse_retry_after(lowered, now=now)
    api_msg = _safe_api_message(body)
    api_msg_lower = api_msg.lower()

    if status_code == 429:
        delay = retry_after if retry_after is not None else 60.0
        return RateLimitExceededError(
            "GitHub API rate limit exceeded (HTTP 429)",
            status_code=429,
            error_code="rate_limited",
            retry_after=delay,
            reset_at=reset_at,
        )

    if status_code == 403:
        is_rate_limit = (
            lowered.get("x-ratelimit-remaining") == "0"
            or "retry-after" in lowered
            or "secondary rate limit" in api_msg_lower
            or "rate limit" in api_msg_lower
            or "abuse detection" in api_msg_lower
        )
        if is_rate_limit:
            delay = retry_after if retry_after is not None else 60.0
            return RateLimitExceededError(
                "GitHub API rate limit or secondary rate limit (HTTP 403)",
                status_code=403,
                error_code="rate_limited",
                retry_after=delay,
                reset_at=reset_at,
            )
        return PermanentGitHubError(
            "GitHub API permission denied or forbidden (HTTP 403)",
            status_code=403,
            error_code="forbidden",
        )

    if status_code in (500, 502, 503, 504):
        return TransientGitHubError(
            f"GitHub API temporary server error (HTTP {status_code})",
            status_code=status_code,
            error_code=f"http_{status_code}",
            retry_after=retry_after,
        )

    if status_code == 401:
        return PermanentGitHubError(
            "GitHub API authentication failed (HTTP 401)",
            status_code=401,
            error_code="unauthorized",
        )
    if status_code == 404:
        return PermanentGitHubError(
            "GitHub API resource not found (HTTP 404)",
            status_code=404,
            error_code="not_found",
        )
    if status_code == 409:
        return PermanentGitHubError(
            "GitHub API resource conflict (HTTP 409)",
            status_code=409,
            error_code="conflict",
        )
    if status_code == 422:
        return PermanentGitHubError(
            f"GitHub API validation failed (HTTP 422): {api_msg or 'unprocessable entity'}",
            status_code=422,
            error_code="validation_failed",
        )

    return PermanentGitHubError(
        f"GitHub API request failed (HTTP {status_code})",
        status_code=status_code,
        error_code=f"http_{status_code}",
    )


def compute_backoff_delay(
    attempt: int,
    retry_config: RetryConfig,
    retry_after: float | None = None,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """Compute bounded exponential backoff with jitter, respecting retry_after."""
    exp_delay = min(
        retry_config.max_delay_seconds,
        retry_config.base_delay_seconds * (2 ** max(0, attempt)),
    )
    jitter = rng(0.0, retry_config.jitter_seconds)
    computed = exp_delay + jitter
    if retry_after is not None:
        return max(retry_after, computed)
    return computed


class GitHubClient:
    """Thin, retry-aware GitHub REST API wrapper."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.github.com",
        session: requests.Session | None = None,
        retry_config: RetryConfig | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if not token or not token.strip():
            raise ValueError("GitHub token must not be empty")
        self._base_url = base_url.rstrip("/")
        self._parsed_base = urlparse(self._base_url)
        self._session = session or requests.Session()
        self._retry = retry_config or RetryConfig()
        self._sleep = sleep_fn
        self._time = time_fn
        self._rng = rng
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token.strip()}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "idea-club-org-inviter/1.0",
        }

    def _is_same_origin(self, url: str) -> bool:
        parsed = urlparse(url)
        return (
            parsed.scheme == self._parsed_base.scheme
            and parsed.netloc == self._parsed_base.netloc
        )

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        expected_statuses: tuple[int, ...] = (200,),
        allow_404: bool = False,
    ) -> tuple[int, Any, Mapping[str, str]]:
        """Execute a GitHub REST API request with bounded transient retries."""
        if path_or_url.startswith(("http://", "https://")):
            if not self._is_same_origin(path_or_url):
                raise PermanentGitHubError(
                    "Refused request to external origin outside configured API base URL",
                    error_code="invalid_api_origin",
                )
            url = path_or_url
        else:
            url = f"{self._base_url}/{path_or_url.lstrip('/')}"

        last_exc: GitHubError | None = None
        for attempt in range(self._retry.max_attempts):
            try:
                resp = self._session.request(
                    method=method,
                    url=url,
                    headers=self._headers,
                    params=params,
                    json=json_body,
                    timeout=(10, 30),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_exc = TransientGitHubError(
                    f"Network error calling GitHub API: {type(exc).__name__}",
                    error_code="network_error",
                )
                if attempt + 1 >= self._retry.max_attempts:
                    raise last_exc from exc
                delay = compute_backoff_delay(attempt, self._retry, rng=self._rng)
                if delay > self._retry.max_delay_seconds:
                    raise last_exc from exc
                logger.warning(
                    "Transient network error on %s %s; retrying in %.2fs",
                    method,
                    url,
                    delay,
                )
                self._sleep(delay)
                continue
            except requests.RequestException as exc:
                raise PermanentGitHubError(
                    f"Unexpected request failure: {type(exc).__name__}",
                    error_code="request_error",
                ) from exc

            if resp.status_code in expected_statuses or (
                allow_404 and resp.status_code == 404
            ):
                parsed = self._parse_json_safe(resp)
                return resp.status_code, parsed, resp.headers

            parsed_err = self._parse_json_safe(resp)
            err = classify_http_error(
                resp.status_code,
                resp.headers,
                parsed_err,
                now=self._time(),
            )
            if isinstance(err, TransientGitHubError):
                last_exc = err
                if (
                    err.retry_after is not None
                    and err.retry_after > self._retry.max_delay_seconds
                ):
                    raise err
                if attempt + 1 >= self._retry.max_attempts:
                    raise err
                delay = compute_backoff_delay(
                    attempt, self._retry, retry_after=err.retry_after, rng=self._rng
                )
                if delay > self._retry.max_delay_seconds:
                    raise err
                logger.warning(
                    "Transient HTTP %s on %s %s; retrying in %.2fs",
                    resp.status_code,
                    method,
                    url,
                    delay,
                )
                self._sleep(delay)
                continue
            raise err

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _parse_json_safe(resp: requests.Response) -> Any:
        if resp.status_code == 204 or not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def _paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = path
        next_params = dict(params or {})
        for _ in range(max_pages):
            if next_url is None:
                break
            _, data, headers = self.request(
                "GET",
                next_url,
                params=next_params if next_url == path else None,
                expected_statuses=(200,),
            )
            if isinstance(data, list):
                results.extend(data)
            link_header = headers.get("Link") or headers.get("link") or ""
            match = _NEXT_LINK_RE.search(link_header)
            candidate = match.group(1) if match else None
            if candidate is not None and not self._is_same_origin(candidate):
                raise PermanentGitHubError(
                    "Pagination Link target does not match configured API origin",
                    error_code="invalid_api_origin",
                )
            next_url = candidate
            next_params = {}
        return results

    # --- Repository variables ---

    def get_repo_variable(self, owner: str, repo: str, name: str) -> str | None:
        """Read repository variable dynamically. Returns None if API denies (403)."""
        try:
            _, data, _ = self.request(
                "GET",
                f"/repos/{quote(owner)}/{quote(repo)}/actions/variables/{quote(name)}",
                expected_statuses=(200,),
            )
        except PermanentGitHubError as exc:
            if exc.status_code == 403:
                return None
            raise
        if not isinstance(data, dict) or "value" not in data:
            raise PermanentGitHubError(
                f"Malformed variable payload for {name}",
                error_code="invalid_variable_payload",
            )
        return str(data["value"])

    # --- Issues & comments ---

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict[str, Any]:
        _, data, _ = self.request(
            "GET",
            f"/repos/{quote(owner)}/{quote(repo)}/issues/{issue_number}",
            expected_statuses=(200,),
        )
        if not isinstance(data, dict):
            raise PermanentGitHubError("Malformed issue response", error_code="malformed")
        return data

    def list_open_issues(
        self, owner: str, repo: str, per_page: int = 100
    ) -> list[dict[str, Any]]:
        items = self._paginate(
            f"/repos/{quote(owner)}/{quote(repo)}/issues",
            params={
                "state": "open",
                "sort": "created",
                "direction": "asc",
                "per_page": per_page,
            },
        )
        return [item for item in items if "pull_request" not in item]

    def list_issue_comments(
        self, owner: str, repo: str, issue_number: int
    ) -> list[dict[str, Any]]:
        return self._paginate(
            f"/repos/{quote(owner)}/{quote(repo)}/issues/{issue_number}/comments",
            params={"per_page": 100},
        )

    def create_issue_comment(
        self, owner: str, repo: str, issue_number: int, body: str
    ) -> dict[str, Any]:
        _, data, _ = self.request(
            "POST",
            f"/repos/{quote(owner)}/{quote(repo)}/issues/{issue_number}/comments",
            json_body={"body": body},
            expected_statuses=(201,),
        )
        return data if isinstance(data, dict) else {}

    def update_issue_comment(
        self, owner: str, repo: str, comment_id: int, body: str
    ) -> dict[str, Any]:
        _, data, _ = self.request(
            "PATCH",
            f"/repos/{quote(owner)}/{quote(repo)}/issues/comments/{comment_id}",
            json_body={"body": body},
            expected_statuses=(200,),
        )
        return data if isinstance(data, dict) else {}

    def close_issue(
        self, owner: str, repo: str, issue_number: int, state_reason: str = "completed"
    ) -> dict[str, Any]:
        _, data, _ = self.request(
            "PATCH",
            f"/repos/{quote(owner)}/{quote(repo)}/issues/{issue_number}",
            json_body={"state": "closed", "state_reason": state_reason},
            expected_statuses=(200,),
        )
        return data if isinstance(data, dict) else {}

    # --- Users & Organization Invitations ---

    def get_user_by_id(self, user_id: int) -> dict[str, Any]:
        _, data, _ = self.request("GET", f"/user/{user_id}", expected_statuses=(200,))
        if not isinstance(data, dict):
            raise PermanentGitHubError("Malformed user response", error_code="malformed")
        return data

    def get_user_by_login(self, login: str) -> dict[str, Any]:
        _, data, _ = self.request(
            "GET", f"/users/{quote(login)}", expected_statuses=(200,)
        )
        if not isinstance(data, dict):
            raise PermanentGitHubError("Malformed user response", error_code="malformed")
        return data

    def get_org_membership(self, org: str, username: str) -> dict[str, Any] | None:
        status, data, _ = self.request(
            "GET",
            f"/orgs/{quote(org)}/memberships/{quote(username)}",
            expected_statuses=(200,),
            allow_404=True,
        )
        if status == 404:
            return None
        return data if isinstance(data, dict) else None

    def is_org_member(self, org: str, username: str) -> bool:
        status, _, _ = self.request(
            "GET",
            f"/orgs/{quote(org)}/members/{quote(username)}",
            expected_statuses=(204, 302),
            allow_404=True,
        )
        return status == 204

    def list_pending_invitations(self, org: str) -> list[dict[str, Any]]:
        return self._paginate(
            f"/orgs/{quote(org)}/invitations",
            params={"per_page": 100},
        )

    def create_org_invitation(
        self, org: str, invitee_id: int, role: str = "direct_member"
    ) -> dict[str, Any]:
        _, data, _ = self.request(
            "POST",
            f"/orgs/{quote(org)}/invitations",
            json_body={"invitee_id": invitee_id, "role": role},
            expected_statuses=(201,),
        )
        return data if isinstance(data, dict) else {}

    # --- GitHub Actions Workflows & Runs ---

    def dispatch_workflow(
        self,
        owner: str,
        repo: str,
        workflow_file: str,
        ref: str,
        inputs: dict[str, str] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"ref": ref}
        if inputs:
            payload["inputs"] = inputs
        self.request(
            "POST",
            f"/repos/{quote(owner)}/{quote(repo)}/actions/workflows/{quote(workflow_file)}/dispatches",
            json_body=payload,
            expected_statuses=(204,),
        )

    def list_workflow_runs(
        self,
        owner: str,
        repo: str,
        workflow_file: str,
        *,
        status: str | None = None,
        per_page: int = 100,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        path = f"/repos/{quote(owner)}/{quote(repo)}/actions/workflows/{quote(workflow_file)}/runs"
        params: dict[str, Any] | None = {"per_page": per_page}
        if status:
            params["status"] = status
        next_url: str | None = path
        for _ in range(max_pages):
            if next_url is None:
                break
            _, data, headers = self.request(
                "GET",
                next_url,
                params=params if next_url == path else None,
                expected_statuses=(200,),
            )
            if isinstance(data, dict):
                runs = data.get("workflow_runs")
                if isinstance(runs, list):
                    results.extend(runs)
            link_header = headers.get("Link") or headers.get("link") or ""
            match = _NEXT_LINK_RE.search(link_header)
            candidate = match.group(1) if match else None
            if candidate is not None and not self._is_same_origin(candidate):
                raise PermanentGitHubError(
                    "Pagination Link target does not match configured API origin",
                    error_code="invalid_api_origin",
                )
            next_url = candidate
            params = None
        return results

    def get_run_approvals(
        self, owner: str, repo: str, run_id: int
    ) -> list[dict[str, Any]]:
        status, data, _ = self.request(
            "GET",
            f"/repos/{quote(owner)}/{quote(repo)}/actions/runs/{run_id}/approvals",
            expected_statuses=(200,),
            allow_404=True,
        )
        if status == 404 or not isinstance(data, list):
            return []
        return data

