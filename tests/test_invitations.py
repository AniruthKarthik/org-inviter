"""Tests for duplicate prevention, idempotency, and org invitation execution."""

import unittest

from src.identity import ResolvedUser
from src.invitations import ModeAbortedError, execute_invitation
from tests.helpers import FakeGitHubServer


class InvitationTests(unittest.TestCase):
    def test_sends_invitation_with_numeric_invitee_id(self) -> None:
        server = FakeGitHubServer()
        server.add_user(202, "carol")
        client = server.make_client()

        outcome = execute_invitation(
            client,
            "idea-club",
            ResolvedUser(user_id=202, login="carol"),
            check_mode_fn=lambda: "AUTO",
            allowed_modes=("AUTO",),
        )
        self.assertEqual(outcome.result, "invited")
        self.assertEqual(len(server.pending_invitations), 1)
        self.assertEqual(server.pending_invitations[0]["invitee_id"], 202)

    def test_skips_when_already_org_member(self) -> None:
        server = FakeGitHubServer()
        server.add_user(202, "carol")
        server.members.add("carol")
        client = server.make_client()

        outcome = execute_invitation(
            client,
            "idea-club",
            ResolvedUser(user_id=202, login="carol"),
            check_mode_fn=lambda: "AUTO",
            allowed_modes=("AUTO",),
        )
        self.assertEqual(outcome.result, "already_member")
        self.assertEqual(server.pending_invitations, [])

    def test_skips_when_invitation_already_pending(self) -> None:
        server = FakeGitHubServer()
        server.add_user(202, "carol")
        server.pending_invitations.append({"id": 501, "login": "carol"})
        client = server.make_client()

        outcome = execute_invitation(
            client,
            "idea-club",
            ResolvedUser(user_id=202, login="carol"),
            check_mode_fn=lambda: "AUTO",
            allowed_modes=("AUTO",),
        )
        self.assertEqual(outcome.result, "already_pending")
        self.assertEqual(len(server.pending_invitations), 1)

    def test_mode_recheck_aborts_before_post_when_switched_to_off(self) -> None:
        server = FakeGitHubServer()
        server.add_user(202, "carol")
        client = server.make_client()
        modes = iter(["AUTO", "OFF"])

        with self.assertRaises(ModeAbortedError) as ctx:
            execute_invitation(
                client,
                "idea-club",
                ResolvedUser(user_id=202, login="carol"),
                check_mode_fn=lambda: next(modes),
                allowed_modes=("AUTO",),
            )
        self.assertEqual(ctx.exception.current_mode, "OFF")
        self.assertEqual(server.pending_invitations, [])


if __name__ == "__main__":
    unittest.main()

