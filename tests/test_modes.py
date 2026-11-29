"""Tests for AUTO, MANUAL, OFF modes, mode transitions, duplicates, and recovery."""

import unittest

from src.configuration import ConfigurationError
from src.intake import handle_intake
from src.processor import (
    process_auto_queue,
    process_manual_issue,
    validate_manual_request,
)
from src.reconciliation import reconcile_queue
from tests.helpers import FakeGitHubServer, FakeResponse


class ModesAndRecoveryTests(unittest.TestCase):
    def test_auto_mode_end_to_end_and_duplicate_issues_by_same_user(self) -> None:
        server = FakeGitHubServer(join_mode="AUTO")
        server.create_issue(1, "alice", 101, created_at="2026-11-29T10:00:01Z")
        server.create_issue(2, "alice", 101, created_at="2026-11-29T10:00:02Z")
        server.create_issue(3, "bob", 102, created_at="2026-11-29T10:00:03Z")

        gh_client = server.make_client(actor="github_actions")
        cfg = server.make_config(join_mode="AUTO")
        for num in (1, 2, 3):
            res = handle_intake(gh_client, cfg, issue_number=num)
            self.assertEqual(res, "dispatched_auto")

        app_client = server.make_client(actor="app")
        summary = process_auto_queue(app_client, gh_client, cfg, current_run_id=1)
        self.assertEqual(summary["results"], {1: "invited", 2: "already_pending", 3: "invited"})
        self.assertEqual(len(server.pending_invitations), 2)
        for num in (1, 2, 3):
            self.assertEqual(server.issues[num]["state"], "closed")

    def test_off_mode_records_request_keeps_open_and_blocks_in_auto(self) -> None:
        server = FakeGitHubServer(join_mode="OFF")
        server.create_issue(10, "carol", 103)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")

        res = handle_intake(gh_client, server.make_config(join_mode="OFF"), issue_number=10)
        self.assertEqual(res, "blocked_off")
        self.assertEqual(server.issues[10]["state"], "open")
        self.assertEqual(server.pending_invitations, [])
        self.assertEqual(server.dispatches, [])

        # Admin switches OFF -> AUTO
        server.variables["JOIN_MODE"] = "AUTO"
        auto_cfg = server.make_config(join_mode="AUTO")

        # Reconciliation & AUTO worker must NOT auto-invite OFF-originated issue #10
        rec = reconcile_queue(gh_client, auto_cfg)
        self.assertEqual(rec["skipped_off_origin"], [10])
        self.assertFalse(rec["dispatched_auto"])

        summary = process_auto_queue(app_client, gh_client, auto_cfg, current_run_id=2)
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(server.issues[10]["state"], "open")
        self.assertEqual(server.pending_invitations, [])

        # Admin switches to MANUAL and explicitly approves #10 -> succeeds!
        server.variables["JOIN_MODE"] = "MANUAL"
        manual_cfg = server.make_config(join_mode="MANUAL")
        outcome = process_manual_issue(
            app_client, gh_client, manual_cfg, issue_number=10, current_run_id=3
        )
        self.assertEqual(outcome, "invited")
        self.assertEqual(server.issues[10]["state"], "closed")
        self.assertEqual(len(server.pending_invitations), 1)

    def test_manual_mode_per_issue_approval_isolation_and_rejection(self) -> None:
        server = FakeGitHubServer(join_mode="MANUAL")
        server.create_issue(21, "dave", 104)
        server.create_issue(22, "eve", 105)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")
        cfg = server.make_config(join_mode="MANUAL")

        fixed_now = lambda: 1700000000.0  # 2023-11-14T22:13:20Z
        self.assertEqual(
            handle_intake(gh_client, cfg, issue_number=21, time_fn=fixed_now),
            "dispatched_manual",
        )
        self.assertEqual(
            handle_intake(gh_client, cfg, issue_number=22, time_fn=fixed_now),
            "dispatched_manual",
        )
        self.assertEqual(
            [d["body"]["inputs"]["issue_number"] for d in server.dispatches],
            ["21", "22"],
        )

        # Approving #21 invites ONLY #21, leaving #22 open & uninvited
        self.assertEqual(
            process_manual_issue(
                app_client, gh_client, cfg, issue_number=21, current_run_id=10, time_fn=fixed_now
            ),
            "invited",
        )
        self.assertEqual(server.issues[21]["state"], "closed")
        self.assertEqual(server.issues[22]["state"], "open")
        self.assertEqual([inv["invitee_id"] for inv in server.pending_invitations], [104])

        # Simulate #22 approval rejected -> reconciliation must not spam new runs & #22 stays open
        server.workflow_runs["manual-approval.yml"].append(
            {
                "id": 9001,
                "display_title": "Manual approval: issue #22",
                "status": "completed",
                "created_at": "2023-11-14T22:14:00Z",
                "updated_at": "2023-11-14T22:15:00Z",
            }
        )
        server.run_approvals[9001] = [{"state": "rejected"}]
        rec = reconcile_queue(gh_client, cfg, time_fn=lambda: 1700000200.0)
        self.assertEqual(rec["skipped_rejected"], [22])
        self.assertEqual(rec["dispatched_manual"], [])
        self.assertEqual(server.issues[22]["state"], "open")

    def test_manual_to_auto_transition_processes_manual_origin_requests(self) -> None:
        server = FakeGitHubServer(join_mode="MANUAL")
        server.create_issue(30, "frank", 106)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")
        handle_intake(gh_client, server.make_config(join_mode="MANUAL"), issue_number=30)

        server.variables["JOIN_MODE"] = "AUTO"
        auto_cfg = server.make_config(join_mode="AUTO")
        summary = process_auto_queue(app_client, gh_client, auto_cfg, current_run_id=5)
        self.assertEqual(summary["results"], {30: "invited"})
        self.assertEqual(server.issues[30]["state"], "closed")

    def test_auto_to_manual_transition_stops_mid_batch(self) -> None:
        server = FakeGitHubServer(join_mode="AUTO")
        server.create_issue(40, "gina", 107, created_at="2026-11-29T10:00:01Z")
        server.create_issue(41, "henry", 108, created_at="2026-11-29T10:00:02Z")
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")

        orig_create = server.handle

        def switch_after_first(method: str, url: str, **kwargs: object) -> FakeResponse:
            resp = orig_create(method, url, **kwargs)
            if method == "POST" and url.endswith("/invitations"):
                server.variables["JOIN_MODE"] = "MANUAL"
            return resp

        server.handle = switch_after_first  # type: ignore[method-assign]
        summary = process_auto_queue(
            app_client, gh_client, server.make_config(join_mode="AUTO"), current_run_id=6
        )
        self.assertEqual(summary["results"], {40: "invited"})
        self.assertEqual(server.issues[40]["state"], "closed")
        self.assertEqual(server.issues[41]["state"], "open")

    def test_crash_recovery_after_invite_succeeds_before_issue_close(self) -> None:
        server = FakeGitHubServer(join_mode="AUTO")
        server.create_issue(50, "ivan", 109)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")
        cfg = server.make_config(join_mode="AUTO")

        # Fail PATCH /issues/50 (simulating runner crash right after POST /invitations)
        fail_close = True

        def hook(method: str, path: str, _body: object) -> FakeResponse | None:
            if fail_close and method == "PATCH" and path.endswith("/issues/50"):
                return FakeResponse(500, {"message": "Internal Error"})
            return None

        server.fault_hooks.append(hook)
        process_auto_queue(
            app_client, gh_client, cfg, current_run_id=7, time_fn=lambda: 1700000000.0
        )
        self.assertEqual(len(server.pending_invitations), 1)
        self.assertEqual(server.issues[50]["state"], "open")

        # Recovery run sees existing pending invite, does NOT send a second invite, closes #50
        fail_close = False
        summary = process_auto_queue(
            app_client,
            gh_client,
            cfg,
            current_run_id=8,
            time_fn=lambda: 1700005000.0,
        )
        self.assertEqual(summary["results"], {50: "already_pending"})
        self.assertEqual(len(server.pending_invitations), 1)
        self.assertEqual(server.issues[50]["state"], "closed")

    def test_permanent_error_keeps_issue_open_and_hides_raw_api_body(self) -> None:
        server = FakeGitHubServer(join_mode="AUTO")
        server.create_issue(60, "ghost-deleted", 999999, ensure_user_exists=False)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")
        cfg = server.make_config(join_mode="AUTO")

        summary = process_auto_queue(app_client, gh_client, cfg, current_run_id=9)
        self.assertEqual(summary["results"], {60: "permanent_error"})
        self.assertEqual(server.issues[60]["state"], "open")
        comment_body = server.comments[60][-1]["body"]
        self.assertNotIn("Not Found", comment_body)
        self.assertIn("could not be verified", comment_body)

    def test_manual_validate_refuses_when_off_or_closed(self) -> None:
        server = FakeGitHubServer(join_mode="OFF")
        server.create_issue(70, "judy", 110)
        gh_client = server.make_client(actor="github_actions")
        with self.assertRaises(ConfigurationError):
            validate_manual_request(gh_client, server.make_config(join_mode="OFF"), issue_number=70)

        server.variables["JOIN_MODE"] = "MANUAL"
        server.issues[70]["state"] = "closed"
        with self.assertRaises(ConfigurationError):
            validate_manual_request(gh_client, server.make_config(join_mode="MANUAL"), issue_number=70)

    def test_manual_process_aborts_if_mode_switched_to_off_before_execution(self) -> None:
        server = FakeGitHubServer(join_mode="OFF")
        server.create_issue(71, "kate", 111)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")
        res = process_manual_issue(
            app_client, gh_client, server.make_config(join_mode="MANUAL"), issue_number=71
        )
        self.assertEqual(res, "aborted_off")
        self.assertEqual(server.issues[71]["state"], "open")
        self.assertEqual(server.pending_invitations, [])


if __name__ == "__main__":
    unittest.main()

