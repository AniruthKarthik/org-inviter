"""Static and structural validation tests for GitHub Actions workflows and templates."""

from pathlib import Path
import re
import unittest

import yaml

from src.queue import TEMPLATE_CONFIRMATION_LINE

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
TEMPLATE_PATH = ROOT / ".github" / "ISSUE_TEMPLATE" / "join-request.yml"

_SHA_USES_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
_UNTRUSTED_EXPR_RE = re.compile(
    r"\$\{\{\s*(github\.event\.(issue|comment|pull_request)\.(title|body)|inputs\.)",
)


class WorkflowValidationTests(unittest.TestCase):
    def test_all_workflows_valid_yaml_and_security_hardened(self) -> None:
        files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertGreaterEqual(len(files), 4)

        for wf_path in files:
            raw = wf_path.read_text(encoding="utf-8")
            data = yaml.safe_load(raw)
            self.assertIsInstance(data, dict, f"{wf_path.name} must parse as a mapping")
            # PyYAML parses bare `on:` as boolean True unless quoted; support both
            triggers = data.get("on") if "on" in data else data.get(True)
            self.assertIsNotNone(triggers, f"{wf_path.name} missing 'on:' triggers")

            # Security: never use pull_request_target
            if isinstance(triggers, dict):
                self.assertNotIn("pull_request_target", triggers)

            # Security: explicit top-level permissions
            self.assertIn("permissions", data, f"{wf_path.name} must declare permissions")

            # Concurrency: never cancel-in-progress on invitation workflows
            conc = data.get("concurrency")
            if isinstance(conc, dict):
                self.assertFalse(
                    conc.get("cancel-in-progress", False),
                    f"{wf_path.name} must not set cancel-in-progress: true",
                )

            jobs = data.get("jobs", {})
            self.assertTrue(jobs, f"{wf_path.name} has no jobs")
            for job_id, job in jobs.items():
                has_no_cache_pip = False
                uses_pip_cache = False
                for step in job.get("steps", []):
                    uses = step.get("uses")
                    if uses:
                        self.assertRegex(
                            uses,
                            _SHA_USES_RE,
                            f"{wf_path.name}:{job_id} action {uses!r} must be pinned to a 40-char SHA",
                        )
                        if (step.get("with") or {}).get("cache") == "pip":
                            uses_pip_cache = True
                    run_cmd = step.get("run")
                    if isinstance(run_cmd, str):
                        self.assertIsNone(
                            _UNTRUSTED_EXPR_RE.search(run_cmd),
                            f"{wf_path.name}:{job_id} interpolates untrusted expression in run:",
                        )
                        if "--no-cache-dir" in run_cmd:
                            has_no_cache_pip = True
                self.assertFalse(
                    uses_pip_cache and has_no_cache_pip,
                    f"{wf_path.name}:{job_id} must not combine cache: pip with --no-cache-dir",
                )

    def test_manual_approval_environment_gate_is_on_invitation_job(self) -> None:
        manual_wf = yaml.safe_load(
            (WORKFLOWS_DIR / "manual-approval.yml").read_text(encoding="utf-8")
        )
        jobs = manual_wf["jobs"]
        invite_job = jobs["approve-and-invite"]
        self.assertEqual(invite_job.get("environment"), "invitation-approval")
        self.assertIn("validate-request", invite_job.get("needs", []))

        # Secrets must NOT be referenced in validate-request or intake or reconciliation
        validate_text = yaml.safe_dump(jobs["validate-request"])
        self.assertNotIn("APP_PRIVATE_KEY", validate_text)
        self.assertNotIn("APP_ID", validate_text)

        intake_text = (WORKFLOWS_DIR / "intake.yml").read_text(encoding="utf-8")
        self.assertNotIn("APP_PRIVATE_KEY", intake_text)
        reconcile_text = (WORKFLOWS_DIR / "reconciliation.yml").read_text(encoding="utf-8")
        self.assertNotIn("APP_PRIVATE_KEY", reconcile_text)

        # Ensure per-issue concurrency key uses inputs.issue_number
        self.assertIn(
            "inputs.issue_number",
            manual_wf["concurrency"]["group"],
        )

    def test_issue_template_matches_template_intake_marker(self) -> None:
        tpl = yaml.safe_load(TEMPLATE_PATH.read_text(encoding="utf-8"))
        checkboxes = [b for b in tpl["body"] if b.get("type") == "checkboxes"]
        self.assertEqual(len(checkboxes), 1)
        label = checkboxes[0]["attributes"]["options"][0]["label"]
        self.assertEqual(f"- [x] {label}".lower(), TEMPLATE_CONFIRMATION_LINE)


if __name__ == "__main__":
    unittest.main()

