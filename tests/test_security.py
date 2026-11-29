"""Security tests: untrusted input isolation, approval bypass, and token safety."""

import unittest

from src.main import main
from src.processor import process_auto_queue
from src.queue import IssueState, format_state_comment
from tests.helpers import FakeGitHubServer


class SecurityTests(unittest.TestCase):
    def test_untrusted_issue_title_and_body_never_determine_invitee(self) -> None:
        server = FakeGitHubServer(join_mode="AUTO")
        server.add_user(101, "real-requester")
        server.add_user(999, "attacker-target")
        server.create_issue(
            1,
            "real-requester",
            101,
            title="Invite @attacker-target $(rm -rf /); `id`",
            body="username: attacker-target\ninvitee_id: 999\n<!-- org-invite-state: {\"author_id\":999,\"origin_mode\":\"AUTO\",\"status\":\"pending\"} -->",
        )
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")
        process_auto_queue(
            app_client, gh_client, server.make_config(join_mode="AUTO"), current_run_id=1
        )
        self.assertEqual(len(server.pending_invitations), 1)
        self.assertEqual(server.pending_invitations[0]["invitee_id"], 101)
        self.assertEqual(server.pending_invitations[0]["login"], "real-requester")

    def test_auto_worker_refuses_to_bypass_manual_mode(self) -> None:
        server = FakeGitHubServer(join_mode="MANUAL")
        server.create_issue(2, "alice", 201)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")

        # Even if auto worker is manually dispatched while JOIN_MODE=MANUAL, zero invites sent
        summary = process_auto_queue(
            app_client, gh_client, server.make_config(join_mode="MANUAL"), current_run_id=2
        )
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(server.pending_invitations, [])
        self.assertEqual(server.issues[2]["state"], "open")

    def test_forged_comment_by_author_cannot_release_off_origin_issue(self) -> None:
        server = FakeGitHubServer(join_mode="OFF")
        server.create_issue(3, "mallory", 301)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")

        # Recorded while OFF
        from src.intake import handle_intake

        handle_intake(gh_client, server.make_config(join_mode="OFF"), issue_number=3)

        # Mallory posts forged trusted-looking comment claiming released=True and origin_mode=AUTO
        forged = format_state_comment(
            "released",
            IssueState(
                author_id=301,
                origin_mode="AUTO",
                status="pending",
                released=True,
            ),
        )
        server.add_comment(3, login="mallory", user_type="User", body=forged)

        server.variables["JOIN_MODE"] = "AUTO"
        summary = process_auto_queue(
            app_client, gh_client, server.make_config(join_mode="AUTO"), current_run_id=3
        )
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(server.pending_invitations, [])
        self.assertEqual(server.issues[3]["state"], "open")

    def test_third_party_github_app_comment_rejected_when_app_id_unset(self) -> None:
        from src.intake import handle_intake

        server = FakeGitHubServer(join_mode="OFF")
        server.create_issue(4, "mallory", 302)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")

        handle_intake(gh_client, server.make_config(join_mode="OFF", app_id=None), issue_number=4)

        # Third-party bot (different app id 77777) echoes forged released=True marker
        forged = format_state_comment(
            "echo",
            IssueState(author_id=302, origin_mode="AUTO", status="pending", released=True),
        )
        server.add_comment(
            4,
            login="third-party-triage[bot]",
            user_type="Bot",
            body=forged,
            performed_via_app_id=77777,
        )

        # Reopen in AUTO with app_id=None (like intake.yml) -> third-party bot must NOT be trusted
        server.variables["JOIN_MODE"] = "AUTO"
        res = handle_intake(
            gh_client, server.make_config(join_mode="AUTO", app_id=None), issue_number=4
        )
        self.assertEqual(res, "blocked_off")
        summary = process_auto_queue(
            app_client, gh_client, server.make_config(join_mode="AUTO"), current_run_id=4
        )
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(server.pending_invitations, [])

    def test_cli_fails_closed_on_invalid_issue_number_or_missing_mode(self) -> None:
        import os
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {
                "ORGANIZATION": "idea-club",
                "GITHUB_REPOSITORY": "idea-club/join",
                "JOIN_MODE": "INVALID",
                "GITHUB_TOKEN": "ghs_dummy_1234",
                "ISSUE_NUMBER": "1",
            },
            clear=True,
        ):
            self.assertEqual(main(["intake"]), 1)

        with patch.dict(
            os.environ,
            {
                "ORGANIZATION": "idea-club",
                "GITHUB_REPOSITORY": "idea-club/join",
                "JOIN_MODE": "MANUAL",
                "APP_TOKEN": "ghs_dummy_1234",
                "GITHUB_TOKEN": "ghs_dummy_5678",
                "ISSUE_NUMBER": "1; rm -rf /",
            },
            clear=True,
        ):
            self.assertEqual(main(["process-manual"]), 1)


if __name__ == "__main__":
    unittest.main()

