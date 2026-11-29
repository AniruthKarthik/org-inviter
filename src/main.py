"""CLI entrypoint invoked by GitHub Actions workflows."""

from __future__ import annotations

import argparse
import os
import re
import sys

from src.configuration import ConfigurationError, configure_logging, load_config
from src.github_client import GitHubClient, GitHubError
from src.intake import handle_intake
from src.processor import process_auto_queue, process_manual_issue, validate_manual_request
from src.reconciliation import reconcile_queue

_INT_RE = re.compile(r"^[1-9][0-9]*$")


def _parse_positive_int_str(raw: str | None, name: str) -> int:
    if raw is None or not _INT_RE.match(raw.strip()):
        raise ConfigurationError(f"{name} must be a positive integer, got {raw!r}")
    return int(raw.strip())


def _parse_optional_run_id(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    if not _INT_RE.match(raw.strip()):
        return None
    return int(raw.strip())


def _default_ref() -> str:
    for key in ("DISPATCH_REF", "GITHUB_REF_NAME"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return "main"


def _write_step_summary(summary_path: str | None, data: dict[str, object]) -> None:
    if not summary_path:
        return
    lines = [
        "### Manual Invitation Approval Request",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Issue | #{data['issue_number']} |",
        f"| Author Login | `@{data['author_login']}` |",
        f"| Author User ID | `{data['author_id']}` |",
        f"| Origin Mode | `{data['origin_mode']}` |",
        f"| Current JOIN_MODE | `{data['join_mode']}` |",
    ]
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GitHub Organization Invitation Automation")
    parser.add_argument(
        "command",
        choices=(
            "intake",
            "process-auto",
            "validate-manual",
            "process-manual",
            "reconcile",
        ),
    )
    args = parser.parse_args(argv)

    secrets = [
        os.environ.get("APP_TOKEN", ""),
        os.environ.get("GITHUB_TOKEN", ""),
        os.environ.get("APP_PRIVATE_KEY", ""),
        os.environ.get("APP_ID", ""),
    ]
    logger = configure_logging(secrets=secrets)

    try:
        config = load_config(os.environ)
    except ConfigurationError as exc:
        logger.error("Configuration validation failed (fail closed): %s", exc)
        return 1

    try:
        if args.command == "intake":
            gh_token = os.environ.get("GITHUB_TOKEN", "")
            issue_number = _parse_positive_int_str(
                os.environ.get("ISSUE_NUMBER"), "ISSUE_NUMBER"
            )
            client = GitHubClient(gh_token, base_url=config.api_base_url)
            result = handle_intake(
                client,
                config,
                issue_number=issue_number,
                ref=_default_ref(),
            )
            logger.info("Intake completed for issue #%s: %s", issue_number, result)
            return 0

        if args.command == "validate-manual":
            gh_token = os.environ.get("GITHUB_TOKEN", "")
            issue_number = _parse_positive_int_str(
                os.environ.get("ISSUE_NUMBER"), "ISSUE_NUMBER"
            )
            client = GitHubClient(gh_token, base_url=config.api_base_url)
            summary = validate_manual_request(client, config, issue_number=issue_number)
            _write_step_summary(os.environ.get("GITHUB_STEP_SUMMARY"), summary)
            logger.info(
                "Validated manual request issue #%s for user_id=%s",
                issue_number,
                summary["author_id"],
            )
            return 0

        if args.command == "process-auto":
            app_token = os.environ.get("APP_TOKEN", "")
            gh_token = os.environ.get("GITHUB_TOKEN", "")
            app_client = GitHubClient(app_token, base_url=config.api_base_url)
            actions_client = GitHubClient(gh_token, base_url=config.api_base_url)
            run_id = _parse_optional_run_id(os.environ.get("GITHUB_RUN_ID"))
            summary = process_auto_queue(
                app_client,
                actions_client,
                config,
                current_run_id=run_id,
            )
            logger.info("AUTO processor finished: %s", summary)
            return 0

        if args.command == "process-manual":
            app_token = os.environ.get("APP_TOKEN", "")
            gh_token = os.environ.get("GITHUB_TOKEN", "")
            issue_number = _parse_positive_int_str(
                os.environ.get("ISSUE_NUMBER"), "ISSUE_NUMBER"
            )
            app_client = GitHubClient(app_token, base_url=config.api_base_url)
            actions_client = GitHubClient(gh_token, base_url=config.api_base_url)
            run_id = _parse_optional_run_id(os.environ.get("GITHUB_RUN_ID"))
            result = process_manual_issue(
                app_client,
                actions_client,
                config,
                issue_number=issue_number,
                current_run_id=run_id,
            )
            logger.info("MANUAL processor finished for issue #%s: %s", issue_number, result)
            return 0

        if args.command == "reconcile":
            gh_token = os.environ.get("GITHUB_TOKEN", "")
            client = GitHubClient(gh_token, base_url=config.api_base_url)
            summary = reconcile_queue(client, config, ref=_default_ref())
            logger.info("Reconciliation finished: %s", summary)
            return 0

    except (ConfigurationError, GitHubError, ValueError) as exc:
        logger.error("Execution error: %s", exc)
        return 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
