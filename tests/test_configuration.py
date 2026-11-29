"""Tests for configuration validation and secret redaction."""

import logging
import unittest

from src.configuration import (
    ConfigurationError,
    SecretRedactingFilter,
    load_config,
    parse_join_mode,
)


class ConfigurationTests(unittest.TestCase):
    def _base_env(self) -> dict[str, str]:
        return {
            "ORGANIZATION": "idea-club",
            "GITHUB_REPOSITORY": "idea-club/join",
            "JOIN_MODE": "AUTO",
        }

    def test_valid_modes_accepted(self) -> None:
        for mode in ("AUTO", "MANUAL", "OFF"):
            env = self._base_env()
            env["JOIN_MODE"] = f"  {mode}  "
            cfg = load_config(env)
            self.assertEqual(cfg.join_mode, mode)

    def test_missing_or_invalid_join_mode_fails_closed(self) -> None:
        for bad in (None, "", "   ", "auto", "enabled", "ON", "DEBUG"):
            with self.assertRaises(ConfigurationError):
                parse_join_mode(bad)

        env = self._base_env()
        del env["JOIN_MODE"]
        with self.assertRaises(ConfigurationError):
            load_config(env)

    def test_invalid_organization_rejected(self) -> None:
        for bad in ("", "   ", "bad/org", "-bad", "bad-", "has spaces"):
            env = self._base_env()
            env["ORGANIZATION"] = bad
            with self.assertRaises(ConfigurationError):
                load_config(env)

    def test_invalid_repository_rejected(self) -> None:
        for bad in ("", "no-slash", "a/b/c", "bad repo/name"):
            env = self._base_env()
            env["GITHUB_REPOSITORY"] = bad
            with self.assertRaises(ConfigurationError):
                load_config(env)

    def test_optional_variables_validated_with_defaults(self) -> None:
        cfg = load_config(self._base_env())
        self.assertEqual(cfg.intake_mode, "ALL")
        self.assertEqual(cfg.max_retries, 5)
        self.assertEqual(cfg.invitation_delay_seconds, 2.0)
        self.assertEqual(cfg.queue_batch_size, 20)

        env = self._base_env()
        env["INTAKE_MODE"] = "TEMPLATE"
        env["MAX_RETRIES"] = "7"
        env["INVITATION_DELAY_SECONDS"] = "1.5"
        env["QUEUE_BATCH_SIZE"] = "10"
        cfg2 = load_config(env)
        self.assertEqual(cfg2.intake_mode, "TEMPLATE")
        self.assertEqual(cfg2.max_retries, 7)
        self.assertEqual(cfg2.invitation_delay_seconds, 1.5)
        self.assertEqual(cfg2.queue_batch_size, 10)

        env_bad = self._base_env()
        env_bad["MAX_RETRIES"] = "999"
        with self.assertRaises(ConfigurationError):
            load_config(env_bad)

        env_bad_intake = self._base_env()
        env_bad_intake["INTAKE_MODE"] = "ANY"
        with self.assertRaises(ConfigurationError):
            load_config(env_bad_intake)

    def test_secret_redaction_filter(self) -> None:
        flt = SecretRedactingFilter(["supersecretvalue", "123456"])
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="token=%s pat=ghp_abcdef1234567890 key=-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
            args=("supersecretvalue",),
            exc_info=None,
        )
        flt.filter(record)
        rendered = record.getMessage()
        self.assertNotIn("supersecretvalue", rendered)
        self.assertNotIn("ghp_abcdef1234567890", rendered)
        self.assertNotIn("BEGIN RSA PRIVATE KEY", rendered)
        self.assertIn("[REDACTED]", rendered)

    def test_secret_redaction_filter_handles_non_string_exception_args(self) -> None:
        flt = SecretRedactingFilter(["ghs_secret_token_999"])
        err = RuntimeError("failure with token ghs_secret_token_999")
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Execution error: %s",
            args=(err,),
            exc_info=None,
        )
        flt.filter(record)
        rendered = record.getMessage()
        self.assertNotIn("ghs_secret_token_999", rendered)
        self.assertIn("[REDACTED]", rendered)

    def test_api_base_url_rejects_loopback_lookalike_http(self) -> None:
        env = self._base_env()
        env["GITHUB_API_URL"] = "http://127.0.0.1.attacker.example"
        with self.assertRaises(ConfigurationError):
            load_config(env)


if __name__ == "__main__":
    unittest.main()

