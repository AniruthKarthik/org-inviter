"""Organization membership checks, pending invitation detection, and safe invitation."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Callable

from src.github_client import GitHubClient, PermanentGitHubError
from src.identity import ResolvedUser

logger = logging.getLogger("org_inviter.invitations")


class ModeAbortedError(Exception):
    """Raised when live JOIN_MODE forbids executing an invitation."""

    def __init__(self, current_mode: str) -> None:
        super().__init__(f"Invitation aborted because current JOIN_MODE is {current_mode!r}")
        self.current_mode = current_mode


@dataclass(frozen=True)
class InvitationOutcome:
    """Verified outcome of an organization invitation check or creation."""

    result: str  # "invited" | "already_member" | "already_pending"
    user: ResolvedUser
    invitation_id: int | None = None


def check_existing_membership_or_invitation(
    client: GitHubClient, org: str, user: ResolvedUser
) -> InvitationOutcome | None:
    """Return an existing outcome if user is already a member or has a pending invite."""
    membership = client.get_org_membership(org, user.login)
    if membership is not None:
        state = membership.get("state")
        if state == "active":
            return InvitationOutcome(result="already_member", user=user)
        if state == "pending":
            return InvitationOutcome(result="already_pending", user=user)

    if client.is_org_member(org, user.login):
        return InvitationOutcome(result="already_member", user=user)

    pending = client.list_pending_invitations(org)
    target_login = user.login.lower()
    for inv in pending:
        inv_login = inv.get("login")
        inv_invitee_id = inv.get("invitee_id")
        if (
            isinstance(inv_invitee_id, int) and inv_invitee_id == user.user_id
        ) or (isinstance(inv_login, str) and inv_login.lower() == target_login):
            inv_id = inv.get("id")
            return InvitationOutcome(
                result="already_pending",
                user=user,
                invitation_id=int(inv_id) if isinstance(inv_id, int) else None,
            )

    return None


def execute_invitation(
    client: GitHubClient,
    org: str,
    user: ResolvedUser,
    *,
    check_mode_fn: Callable[[], str],
    allowed_modes: tuple[str, ...],
) -> InvitationOutcome:
    """Verify mode and idempotency, then send an org invitation by numeric user ID."""
    current_mode = check_mode_fn()
    if current_mode not in allowed_modes:
        raise ModeAbortedError(current_mode)

    existing = check_existing_membership_or_invitation(client, org, user)
    if existing is not None:
        return existing

    # Recheck mode immediately before the invitation mutation.
    current_mode = check_mode_fn()
    if current_mode not in allowed_modes:
        raise ModeAbortedError(current_mode)

    try:
        created = client.create_org_invitation(org, invitee_id=user.user_id)
    except PermanentGitHubError as exc:
        if exc.status_code == 422:
            rechecked = check_existing_membership_or_invitation(client, org, user)
            if rechecked is not None:
                return rechecked
        raise

    inv_id = created.get("id")
    return InvitationOutcome(
        result="invited",
        user=user,
        invitation_id=int(inv_id) if isinstance(inv_id, int) else None,
    )

