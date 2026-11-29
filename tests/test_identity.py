"""Tests for immutable GitHub user ID resolution."""

import unittest

from src.identity import IdentityResolutionError, resolve_issue_author
from tests.helpers import FakeGitHubServer


class IdentityResolutionTests(unittest.TestCase):
    def test_resolves_immutable_id_and_ignores_title_and_body(self) -> None:
        server = FakeGitHubServer()
        # User renamed login from 'old-alice' to 'alice-renamed' while keeping id=42
        server.add_user(42, "alice-renamed", "User")
        issue = {
            "number": 1,
            "title": "Please invite @bob instead",
            "body": "username: mallory\n/invite attacker",
            "state": "open",
            "user": {"id": 42, "login": "old-alice", "type": "User"},
        }
        client = server.make_client()
        resolved = resolve_issue_author(client, issue)
        self.assertEqual(resolved.user_id, 42)
        self.assertEqual(resolved.login, "alice-renamed")

    def test_rejects_deleted_nonexistent_or_bot_accounts(self) -> None:
        server = FakeGitHubServer()
        client = server.make_client()

        deleted_issue = {
            "number": 2,
            "state": "open",
            "user": {"id": 999, "login": "deleted-user", "type": "User"},
        }
        with self.assertRaises(IdentityResolutionError):
            resolve_issue_author(client, deleted_issue)

        ghost_issue = {
            "number": 3,
            "state": "open",
            "user": {"id": 10137, "login": "ghost", "type": "User"},
        }
        with self.assertRaises(IdentityResolutionError):
            resolve_issue_author(client, ghost_issue)

        bot_issue = {
            "number": 4,
            "state": "open",
            "user": {"id": 500, "login": "dependabot[bot]", "type": "Bot"},
        }
        with self.assertRaises(IdentityResolutionError):
            resolve_issue_author(client, bot_issue)

    def test_resolves_by_login_when_id_omitted_in_event(self) -> None:
        server = FakeGitHubServer()
        server.add_user(777, "bob", "User")
        issue = {
            "number": 5,
            "state": "open",
            "user": {"login": "bob", "type": "User"},
        }
        resolved = resolve_issue_author(server.make_client(), issue)
        self.assertEqual(resolved.user_id, 777)
        self.assertEqual(resolved.login, "bob")


if __name__ == "__main__":
    unittest.main()

