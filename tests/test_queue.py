"""Tests for durable issue state, FIFO discovery, and cross-workflow turn coordination."""

import unittest

from src.github_client import TransientGitHubError
from src.queue import (
    IssueState,
    acquire_worker_turn,
    discover_open_requests,
    format_state_comment,
    is_issue_eligible_for_intake,
    parse_issue_state,
)
from tests.helpers import FakeGitHubServer


class QueueTests(unittest.TestCase):
    def test_fifo_discovery_filters_prs_and_orders_oldest_first(self) -> None:
        server = FakeGitHubServer()
        server.create_issue(12, "bob", 2, created_at="2026-11-29T10:00:12Z")
        server.create_issue(10, "alice", 1, created_at="2026-11-29T10:00:10Z")
        server.create_issue(11, "pr_user", 3, created_at="2026-11-29T10:00:11Z", is_pr=True)
        server.create_issue(9, "closed_user", 4, state="closed", created_at="2026-11-29T10:00:09Z")

        reqs = discover_open_requests(
            server.make_client(), server.make_config(), app_id=server.app_id
        )
        self.assertEqual([r.number for r in reqs], [10, 12])

    def test_untrusted_user_state_comment_ignored_and_origin_mode_immutable(self) -> None:
        server = FakeGitHubServer()
        server.create_issue(1, "alice", 101)
        # Attacker posts forged state marker claiming origin_mode=AUTO
        forged = format_state_comment(
            "please let me in",
            IssueState(author_id=101, origin_mode="AUTO", status="pending"),
        )
        server.add_comment(1, login="alice", user_type="User", body=forged)

        # Trusted bot posts OFF origin state
        trusted_off = format_state_comment(
            "Invitations disabled",
            IssueState(author_id=101, origin_mode="OFF", status="blocked_off"),
        )
        server.add_comment(
            1, login="github-actions[bot]", user_type="Bot", body=trusted_off
        )

        # Later update by app without released=True must still retain origin_mode=OFF
        later = format_state_comment(
            "Updated",
            IssueState(author_id=101, origin_mode="AUTO", status="pending"),
        )
        server.add_comment(
            1,
            login=f"{server.app_slug}[bot]",
            user_type="Bot",
            body=later,
            performed_via_app_id=server.app_id,
        )

        state = parse_issue_state(server.comments[1], app_id=server.app_id)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state.origin_mode, "OFF")

    def test_reopen_after_app_error_creates_newer_state_instead_of_patching_shadowed_comment(self) -> None:
        from src.intake import handle_intake
        from src.queue import persist_issue_state

        server = FakeGitHubServer(join_mode="AUTO")
        server.create_issue(5, "alice", 105)
        gh_client = server.make_client(actor="github_actions")
        app_client = server.make_client(actor="app")

        # Initial intake comment (#100) by github_actions
        persist_issue_state(
            gh_client,
            server.owner,
            server.repo_name,
            5,
            "queued",
            IssueState(author_id=105, origin_mode="AUTO", status="pending"),
            comments=[],
            actor="github_actions",
        )
        # Newer error comment (#101) by app
        persist_issue_state(
            app_client,
            server.owner,
            server.repo_name,
            5,
            "failed",
            IssueState(author_id=105, origin_mode="AUTO", status="permanent_error"),
            comments=server.comments[5],
            actor="app",
            app_id=server.app_id,
        )
        self.assertEqual(len(server.comments[5]), 2)

        # Reopening issue runs intake as github_actions -> must append newer comment, not patch #100
        handle_intake(gh_client, server.make_config(join_mode="AUTO", app_id=None), issue_number=5)
        self.assertEqual(len(server.comments[5]), 3)
        parsed = parse_issue_state(server.comments[5], app_id=None)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.status, "pending")

    def test_waiting_manual_run_yields_to_earlier_active_auto_run(self) -> None:
        server = FakeGitHubServer()
        # Manual run 1000 waited earlier, then resumed at 22:29:55Z; auto run 2000 started at 22:29:45Z
        server.workflow_runs["manual-approval.yml"] = [
            {"id": 1000, "status": "in_progress", "updated_at": "2023-11-14T22:29:55Z"}
        ]
        server.workflow_runs["invitation-worker.yml"] = [
            {"id": 2000, "status": "in_progress", "updated_at": "2023-11-14T22:29:45Z"}
        ]
        client = server.make_client()
        slept: list[float] = []

        def finish_auto(d: float) -> None:
            slept.append(d)
            server.workflow_runs["invitation-worker.yml"][0]["status"] = "completed"

        acquire_worker_turn(
            client,
            server.owner,
            server.repo_name,
            current_run_id=1000,
            lock_stale_seconds=600,
            max_wait_seconds=10.0,
            poll_interval_seconds=2.0,
            sleep_fn=finish_auto,
            time_fn=lambda: 1700001000.0,
        )
        self.assertEqual(slept, [2.0])

    def test_template_intake_opt_in_filtering(self) -> None:
        server = FakeGitHubServer()
        ordinary = server.create_issue(1, "alice", 10, title="Bug report", body="Something broke")
        templated = server.create_issue(
            2,
            "bob",
            20,
            title="Join request",
            body="### Confirmation\n\n- [X] I would like to request an invitation to join the organization.",
        )
        self.assertTrue(is_issue_eligible_for_intake(ordinary, "ALL"))
        self.assertFalse(is_issue_eligible_for_intake(ordinary, "TEMPLATE"))
        self.assertTrue(is_issue_eligible_for_intake(templated, "TEMPLATE"))

    def test_worker_turn_waits_for_active_older_run_and_recovers_stale_run(self) -> None:
        server = FakeGitHubServer()
        now = 1700001000.0
        server.workflow_runs["invitation-worker.yml"] = [
            {"id": 100, "status": "in_progress", "updated_at": "2023-11-14T22:29:50Z"},  # active (10s old)
            {"id": 90, "status": "in_progress", "updated_at": "2023-11-14T20:00:00Z"},   # stale (>600s)
        ]
        # Note: 1700001000 = 2023-11-14T22:30:00Z -> run 100 is 20s old, run 90 is >2h old
        client = server.make_client()
        slept: list[float] = []

        def fake_sleep(d: float) -> None:
            slept.append(d)
            # Peer run 100 finishes on first wait
            server.workflow_runs["invitation-worker.yml"][0]["status"] = "completed"

        acquire_worker_turn(
            client,
            server.owner,
            server.repo_name,
            current_run_id=105,
            lock_stale_seconds=600,
            max_wait_seconds=20.0,
            poll_interval_seconds=2.0,
            sleep_fn=fake_sleep,
            time_fn=lambda: 1700001000.0,
        )
        self.assertEqual(slept, [2.0])

        # Verify timeout raises TransientGitHubError if active peer never finishes
        server.workflow_runs["invitation-worker.yml"][0]["status"] = "in_progress"
        ticks = iter([1700001000.0, 1700001000.0, 1700001025.0])
        with self.assertRaises(TransientGitHubError):
            acquire_worker_turn(
                client,
                server.owner,
                server.repo_name,
                current_run_id=105,
                lock_stale_seconds=600,
                max_wait_seconds=10.0,
                poll_interval_seconds=2.0,
                sleep_fn=lambda _d: None,
                time_fn=lambda: next(ticks),
            )


if __name__ == "__main__":
    unittest.main()

