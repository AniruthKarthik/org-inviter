"""GitHub issue author identity resolution using immutable numeric user IDs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.github_client import GitHubClient, PermanentGitHubError


class IdentityResolutionError(PermanentGitHubError):
    """Raised when an issue author cannot be resolved to a valid GitHub user."""


@dataclass(frozen=True)
class ResolvedUser:
    """Verified GitHub user identity resolved from an authenticated issue author."""

    user_id: int
    login: str
    user_type: str = "User"


def _is_valid_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def resolve_issue_author(
    client: GitHubClient, issue: Mapping[str, Any]
) -> ResolvedUser:
    """Resolve the immutable numeric GitHub user ID strictly from issue.user.

    Issue title and body are intentionally ignored and never inspected here.
    """
    issue_user = issue.get("user")
    if not isinstance(issue_user, Mapping):
        raise IdentityResolutionError(
            "Issue does not contain an authenticated user object",
            error_code="invalid_author",
        )

    author_type = issue_user.get("type")
    if author_type != "User":
        raise IdentityResolutionError(
            f"Issue author type must be 'User', got {author_type!r}",
            error_code="non_user_author",
        )

    event_login = issue_user.get("login")
    if (
        not isinstance(event_login, str)
        or not event_login.strip()
        or event_login.strip().lower() == "ghost"
    ):
        raise IdentityResolutionError(
            "Issue author account is deleted or unavailable",
            error_code="invalid_author",
        )

    raw_id = issue_user.get("id")
    try:
        if _is_valid_positive_int(raw_id):
            resolved = client.get_user_by_id(int(raw_id))
            expected_id = int(raw_id)
        else:
            resolved = client.get_user_by_login(event_login.strip())
            expected_id = None
    except PermanentGitHubError as exc:
        if exc.status_code == 404:
            raise IdentityResolutionError(
                "Issue author account could not be found on GitHub",
                status_code=404,
                error_code="author_not_found",
            ) from exc
        raise

    resolved_id = resolved.get("id")
    resolved_login = resolved.get("login")
    resolved_type = resolved.get("type")

    if not _is_valid_positive_int(resolved_id):
        raise IdentityResolutionError(
            "Resolved GitHub user has an invalid numeric ID",
            error_code="invalid_author",
        )
    if expected_id is not None and int(resolved_id) != expected_id:
        raise IdentityResolutionError(
            "Resolved GitHub user ID does not match issue author ID",
            error_code="author_id_mismatch",
        )
    if resolved_type != "User":
        raise IdentityResolutionError(
            f"Resolved account is not a standard user ({resolved_type!r})",
            error_code="non_user_author",
        )
    if (
        not isinstance(resolved_login, str)
        or not resolved_login.strip()
        or resolved_login.strip().lower() == "ghost"
    ):
        raise IdentityResolutionError(
            "Resolved GitHub user login is unavailable",
            error_code="invalid_author",
        )

    return ResolvedUser(
        user_id=int(resolved_id),
        login=resolved_login.strip(),
        user_type="User",
    )

