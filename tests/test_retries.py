"""Tests for HTTP error classification, rate limits, and retry behavior."""

import unittest

import requests

from src.github_client import (
    PermanentGitHubError,
    RateLimitExceededError,
    RetryConfig,
    TransientGitHubError,
    classify_http_error,
    compute_backoff_delay,
    parse_retry_after,
)
from tests.helpers import FakeGitHubServer, FakeResponse


class RetryAndRateLimitTests(unittest.TestCase):
    def test_classify_transient_and_permanent_errors(self) -> None:
        self.assertIsInstance(
            classify_http_error(429, {"Retry-After": "12"}), RateLimitExceededError
        )
        self.assertIsInstance(
            classify_http_error(
                403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000045"},
                now=1700000000.0,
            ),
            RateLimitExceededError,
        )
        self.assertIsInstance(
            classify_http_error(
                403, {}, {"message": "You have exceeded a secondary rate limit"}
            ),
            RateLimitExceededError,
        )
        # Non-rate-limit 403 is permanent (permissions / forbidden)
        err_403 = classify_http_error(403, {}, {"message": "Resource not accessible"})
        self.assertIsInstance(err_403, PermanentGitHubError)

        for code in (500, 502, 503, 504):
            self.assertIsInstance(classify_http_error(code, {}), TransientGitHubError)

        for code in (400, 401, 404, 409, 422):
            self.assertIsInstance(classify_http_error(code, {}), PermanentGitHubError)

    def test_parse_retry_after_and_ratelimit_reset(self) -> None:
        delay, reset = parse_retry_after({"Retry-After": "30"}, now=1000.0)
        self.assertEqual(delay, 30.0)
        self.assertEqual(reset, 1030.0)

        delay2, reset2 = parse_retry_after(
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1045"}, now=1000.0
        )
        self.assertEqual(delay2, 45.0)
        self.assertEqual(reset2, 1045.0)

    def test_backoff_respects_retry_after(self) -> None:
        rc = RetryConfig(
            max_attempts=3,
            base_delay_seconds=1.0,
            max_delay_seconds=60.0,
            jitter_seconds=0.5,
        )
        self.assertEqual(
            compute_backoff_delay(0, rc, retry_after=15.0, rng=lambda a, b: b), 15.0
        )
        self.assertEqual(
            compute_backoff_delay(2, rc, retry_after=None, rng=lambda a, b: 0.25), 4.25
        )

    def test_client_retries_503_then_succeeds(self) -> None:
        server = FakeGitHubServer()
        server.add_user(101, "alice")
        sleeps: list[float] = []
        attempts = 0

        def flaky_hook(method: str, path: str, _body: object) -> FakeResponse | None:
            nonlocal attempts
            if path == "/user/101":
                attempts += 1
                if attempts < 3:
                    return FakeResponse(503, {"message": "Service Unavailable"})
            return None

        server.fault_hooks.append(flaky_hook)
        client = server.make_client(sleep_fn=sleeps.append)
        user = client.get_user_by_id(101)
        self.assertEqual(user["login"], "alice")
        self.assertEqual(attempts, 3)
        self.assertEqual(len(sleeps), 2)

    def test_client_retries_network_timeout(self) -> None:
        server = FakeGitHubServer()
        server.add_user(101, "alice")
        client = server.make_client()
        orig_request = client._session.request
        calls = 0

        def timeout_once(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise requests.Timeout("timed out")
            return orig_request(*args, **kwargs)

        client._session.request = timeout_once  # type: ignore[method-assign]
        user = client.get_user_by_id(101)
        self.assertEqual(user["login"], "alice")
        self.assertEqual(calls, 2)

    def test_long_rate_limit_fails_fast_instead_of_blocking_runner(self) -> None:
        server = FakeGitHubServer()
        sleeps: list[float] = []
        server.fault_hooks.append(
            lambda _m, _p, _b: FakeResponse(429, {"message": "Slow down"}, {"Retry-After": "900"})
        )
        client = server.make_client(
            retry_config=RetryConfig(max_attempts=3, max_delay_seconds=60.0),
            sleep_fn=sleeps.append,
        )
        with self.assertRaises(RateLimitExceededError) as ctx:
            client.get_user_by_id(101)
        self.assertEqual(ctx.exception.retry_after, 900.0)
        self.assertEqual(sleeps, [])

    def test_pagination_rejects_external_link_origin(self) -> None:
        server = FakeGitHubServer()
        server.fault_hooks.append(
            lambda _m, p, _b: FakeResponse(
                200,
                [],
                {"Link": '<https://evil.example/steal-token>; rel="next"'},
            )
            if p.endswith("/issues")
            else None
        )
        client = server.make_client()
        with self.assertRaises(PermanentGitHubError) as ctx:
            client.list_open_issues(server.owner, server.repo_name)
        self.assertEqual(ctx.exception.error_code, "invalid_api_origin")


if __name__ == "__main__":
    unittest.main()

