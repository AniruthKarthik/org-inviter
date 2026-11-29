"""Shared fake GitHub API transport and helpers for deterministic tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests

from src.configuration import AppConfig
from src.github_client import GitHubClient, RetryConfig


@dataclass
class FakeResponse:
    """Minimal requests.Response-compatible object."""

    status_code: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def content(self) -> bytes:
        if self.payload is None:
            return b""
        return json.dumps(self.payload).encode("utf-8")

    def json(self) -> Any:
        if self.payload is None:
            raise ValueError("No JSON payload")
        return self.payload


class FakeGitHubServer:
    """In-memory stateful simulation of the GitHub REST API."""

    def __init__(
        self,
        *,
        org: str = "idea-club",
        repo: str = "idea-club/join",
        join_mode: str = "AUTO",
        app_id: int = 99999,
        app_slug: str = "idea-club-inviter",
        allow_variables_api: bool = True,
    ) -> None:
        self.org = org
        self.repo = repo
        self.owner, self.repo_name = repo.split("/", 1)
        self.variables: dict[str, str] = {
            "JOIN_MODE": join_mode,
            "ORGANIZATION": org,
        }
        self.app_id = app_id
        self.app_slug = app_slug
        self.allow_variables_api = allow_variables_api

        self.users_by_id: dict[int, dict[str, Any]] = {}
        self.users_by_login: dict[str, dict[str, Any]] = {}
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.members: set[str] = set()
        self.pending_invitations: list[dict[str, Any]] = []
        self.workflow_runs: dict[str, list[dict[str, Any]]] = {
            "invitation-worker.yml": [],
            "manual-approval.yml": [],
        }
        self.run_approvals: dict[int, list[dict[str, Any]]] = {}
        self.dispatches: list[dict[str, Any]] = []
        self.api_calls: list[tuple[str, str, Any]] = []

        self._next_comment_id = 100
        self._next_invite_id = 500
        self._next_run_id = 8000

        self.fault_hooks: list[
            Callable[[str, str, dict[str, Any] | None], FakeResponse | None]
        ] = []

    def add_user(
        self,
        user_id: int,
        login: str,
        user_type: str = "User",
        *,
        active: bool = True,
    ) -> dict[str, Any]:
        record = {"id": user_id, "login": login, "type": user_type}
        if active:
            self.users_by_id[user_id] = record
            self.users_by_login[login.lower()] = record
        return record

    def create_issue(
        self,
        number: int,
        author_login: str,
        author_id: int,
        *,
        title: str = "Join request",
        body: str = "",
        state: str = "open",
        author_type: str = "User",
        created_at: str | None = None,
        is_pr: bool = False,
        ensure_user_exists: bool = True,
    ) -> dict[str, Any]:
        if ensure_user_exists and author_id not in self.users_by_id:
            self.add_user(author_id, author_login, author_type)
        issue: dict[str, Any] = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "created_at": created_at or f"2026-11-29T10:00:{number:02d}Z",
            "user": {"id": author_id, "login": author_login, "type": author_type},
        }
        if is_pr:
            issue["pull_request"] = {"url": "https://api.github.com/pulls/1"}
        self.issues[number] = issue
        self.comments.setdefault(number, [])
        return issue

    def add_comment(
        self,
        issue_number: int,
        *,
        login: str,
        user_type: str,
        body: str,
        performed_via_app_id: int | None = None,
    ) -> dict[str, Any]:
        cid = self._next_comment_id
        self._next_comment_id += 1
        comment: dict[str, Any] = {
            "id": cid,
            "body": body,
            "user": {"login": login, "type": user_type},
            "created_at": f"2026-11-29T10:05:{cid:02d}Z",
        }
        if performed_via_app_id is not None:
            comment["performed_via_github_app"] = {"id": performed_via_app_id}
        self.comments.setdefault(issue_number, []).append(comment)
        return comment

    def make_session(self, actor: str = "app") -> "_FakeSession":
        return _FakeSession(self, actor=actor)

    def make_client(
        self,
        *,
        actor: str = "app",
        token: str = "ghs_test_token_12345",
        retry_config: RetryConfig | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> GitHubClient:
        return GitHubClient(
            token,
            session=self.make_session(actor=actor),  # type: ignore[arg-type]
            retry_config=retry_config
            or RetryConfig(
                max_attempts=3,
                base_delay_seconds=0.01,
                max_delay_seconds=5.0,
                jitter_seconds=0.0,
            ),
            sleep_fn=sleep_fn or (lambda _d: None),
            time_fn=time_fn or (lambda: 1700000000.0),
            rng=lambda a, _b: a,
        )

    def make_config(self, **overrides: Any) -> AppConfig:
        base: dict[str, Any] = {
            "organization": self.org,
            "repository": self.repo,
            "join_mode": self.variables.get("JOIN_MODE", "AUTO"),
            "intake_mode": "ALL",
            "max_retries": 3,
            "invitation_delay_seconds": 0.0,
            "queue_batch_size": 20,
            "queue_process_interval": 15,
            "lock_stale_seconds": 600,
            "max_retry_delay_seconds": 5.0,
            "app_id": self.app_id,
        }
        base.update(overrides)
        return AppConfig(**base)

    def handle(
        self,
        method: str,
        url: str,
        *,
        actor: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> FakeResponse:
        parsed = urlparse(url)
        path = parsed.path
        qs = parse_qs(parsed.query)
        merged_params: dict[str, Any] = {
            k: v[0] if len(v) == 1 else v for k, v in qs.items()
        }
        if params:
            merged_params.update(params)

        self.api_calls.append((method, path, json_body))

        for hook in list(self.fault_hooks):
            override = hook(method, path, json_body)
            if override is not None:
                return override

        # Variables API
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/actions/variables/([^/]+)", path)
        if m and method == "GET":
            if not self.allow_variables_api:
                return FakeResponse(
                    403, {"message": "Resource not accessible by integration"}
                )
            var_name = m.group(3)
            if var_name not in self.variables:
                return FakeResponse(404, {"message": "Not Found"})
            return FakeResponse(200, {"name": var_name, "value": self.variables[var_name]})

        # Single issue
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/(\d+)", path)
        if m:
            num = int(m.group(3))
            if num not in self.issues:
                return FakeResponse(404, {"message": "Not Found"})
            if method == "GET":
                return FakeResponse(200, self.issues[num])
            if method == "PATCH":
                self.issues[num].update(json_body or {})
                return FakeResponse(200, self.issues[num])

        # List open issues
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues", path)
        if m and method == "GET":
            state = merged_params.get("state", "open")
            direction = merged_params.get("direction", "asc")
            items = [
                i for i in self.issues.values() if state == "all" or i["state"] == state
            ]
            items.sort(
                key=lambda x: (x["created_at"], x["number"]),
                reverse=(direction == "desc"),
            )
            return FakeResponse(200, items)

        # Issue comments
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/(\d+)/comments", path)
        if m:
            num = int(m.group(3))
            if num not in self.issues:
                return FakeResponse(404, {"message": "Not Found"})
            if method == "GET":
                return FakeResponse(200, list(self.comments.get(num, [])))
            if method == "POST":
                login = (
                    "github-actions[bot]"
                    if actor == "github_actions"
                    else f"{self.app_slug}[bot]"
                )
                app_id = None if actor == "github_actions" else self.app_id
                created = self.add_comment(
                    num,
                    login=login,
                    user_type="Bot",
                    body=(json_body or {})["body"],
                    performed_via_app_id=app_id,
                )
                return FakeResponse(201, created)

        # Update comment
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/comments/(\d+)", path)
        if m and method == "PATCH":
            cid = int(m.group(3))
            for clist in self.comments.values():
                for c in clist:
                    if c["id"] == cid:
                        c["body"] = (json_body or {})["body"]
                        return FakeResponse(200, c)
            return FakeResponse(404, {"message": "Not Found"})

        # Users
        m = re.fullmatch(r"/user/(\d+)", path)
        if m and method == "GET":
            uid = int(m.group(1))
            if uid not in self.users_by_id:
                return FakeResponse(404, {"message": "Not Found"})
            return FakeResponse(200, self.users_by_id[uid])

        m = re.fullmatch(r"/users/([^/]+)", path)
        if m and method == "GET":
            login = m.group(1).lower()
            if login not in self.users_by_login:
                return FakeResponse(404, {"message": "Not Found"})
            return FakeResponse(200, self.users_by_login[login])

        # Org membership
        m = re.fullmatch(r"/orgs/([^/]+)/memberships/([^/]+)", path)
        if m and method == "GET":
            org, username = m.group(1), m.group(2).lower()
            if org != self.org:
                return FakeResponse(404, {"message": "Not Found"})
            if username in {u.lower() for u in self.members}:
                return FakeResponse(
                    200, {"state": "active", "user": self.users_by_login.get(username)}
                )
            for inv in self.pending_invitations:
                if (inv.get("login") or "").lower() == username:
                    return FakeResponse(
                        200,
                        {"state": "pending", "user": self.users_by_login.get(username)},
                    )
            return FakeResponse(404, {"message": "Not Found"})

        m = re.fullmatch(r"/orgs/([^/]+)/members/([^/]+)", path)
        if m and method == "GET":
            org, username = m.group(1), m.group(2).lower()
            if org != self.org:
                return FakeResponse(404, {"message": "Not Found"})
            if username in {u.lower() for u in self.members}:
                return FakeResponse(204, None)
            return FakeResponse(404, {"message": "User does not exist or is not a member"})

        # Org invitations
        m = re.fullmatch(r"/orgs/([^/]+)/invitations", path)
        if m:
            org = m.group(1)
            if org != self.org:
                return FakeResponse(404, {"message": "Not Found"})
            if method == "GET":
                return FakeResponse(200, list(self.pending_invitations))
            if method == "POST":
                invitee_id = (json_body or {}).get("invitee_id")
                user = self.users_by_id.get(invitee_id)
                if not user:
                    return FakeResponse(422, {"message": "Invitee does not exist"})
                if user["login"].lower() in {u.lower() for u in self.members}:
                    return FakeResponse(
                        422, {"message": "User is already a member of this organization"}
                    )
                for inv in self.pending_invitations:
                    if (inv.get("login") or "").lower() == user["login"].lower():
                        return FakeResponse(
                            422, {"message": "Invitation already exists"}
                        )
                iid = self._next_invite_id
                self._next_invite_id += 1
                inv = {
                    "id": iid,
                    "login": user["login"],
                    "role": (json_body or {}).get("role", "direct_member"),
                    "invitee_id": user["id"],
                }
                self.pending_invitations.append(inv)
                return FakeResponse(201, inv)

        # Workflow dispatch & runs
        m = re.fullmatch(
            r"/repos/([^/]+)/([^/]+)/actions/workflows/([^/]+)/dispatches", path
        )
        if m and method == "POST":
            wf = m.group(3)
            self.dispatches.append({"workflow": wf, "body": json_body})
            return FakeResponse(204, None)

        m = re.fullmatch(
            r"/repos/([^/]+)/([^/]+)/actions/workflows/([^/]+)/runs", path
        )
        if m and method == "GET":
            wf = m.group(3)
            runs = list(self.workflow_runs.get(wf, []))
            status = merged_params.get("status")
            if status:
                runs = [r for r in runs if r.get("status") == status]
            return FakeResponse(200, {"workflow_runs": runs})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/actions/runs/(\d+)/approvals", path)
        if m and method == "GET":
            run_id = int(m.group(3))
            return FakeResponse(200, list(self.run_approvals.get(run_id, [])))

        return FakeResponse(404, {"message": f"Unhandled route: {method} {path}"})


class _FakeSession:
    def __init__(self, server: FakeGitHubServer, *, actor: str) -> None:
        self.server = server
        self.actor = actor

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        timeout: Any = None,
    ) -> FakeResponse:
        del headers, timeout
        return self.server.handle(
            method, url, actor=self.actor, params=params, json_body=json
        )

