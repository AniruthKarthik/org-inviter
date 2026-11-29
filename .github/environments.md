# Protected Environment Setup (`invitation-approval`)

This repository uses GitHub Actions **Deployment Protection Rules** on the `invitation-approval` environment inside `.github/workflows/manual-approval.yml` (`approve-and-invite` job) to enforce explicit per-issue administrator approval when `JOIN_MODE=MANUAL` (or when releasing requests originally created while `JOIN_MODE=OFF`).

## Why a GitHub Environment Is Required

- Workflow YAML alone (`environment: invitation-approval`) does **not** pause execution until you create the environment in Repository Settings and configure **Required reviewers**.
- Without Required Reviewers configured on `invitation-approval`, GitHub Actions executes `approve-and-invite` immediately without waiting for approval.
- Environment protection rules do **not** transfer automatically when you fork a repository; every fork must recreate the environment and reviewers.

## GitHub Plan Requirements & Limitations

- **Public repositories**: GitHub Environments with Required Reviewers are available on **GitHub Free**, Pro, Team, and Enterprise plans.
- **Private / internal repositories**: GitHub Environments with Required Reviewers require **GitHub Pro, GitHub Team, or GitHub Enterprise** (not available on GitHub Free for private repositories). If your repository is private on a Free plan, GitHub will not enforce required reviewers—keep the repository public or upgrade your plan before enabling `JOIN_MODE=MANUAL`.

## Configuration Steps

1. Open **Settings → Environments** in this repository.
2. Click **New environment** and name it **`invitation-approval`** (exact spelling).
3. Enable **Required reviewers**.
4. Add up to 6 authorized organization maintainers/administrators (users or teams) as required reviewers.
5. **Recommended**: Ensure **Allow administrators to bypass configured protection rules** is unchecked if you want every invitation to require explicit review, and ensure **Prevent self-review** (if available on your plan) or restrict reviewers strictly to trusted maintainers so ordinary issue authors cannot approve their own invitations. (Note: Repository admins/maintainers who are issue authors could approve if they are listed as reviewers; never add general members as reviewers.)
6. Optional **Deployment branches and tags**: Restrict to **Protected branches** or **Selected branches (`main`)** so modified PR branches cannot run against this environment.
7. Click **Save protection rules**.

## Per-Request Approval Guarantee

- `intake.yml` (or `reconciliation.yml`) dispatches a separate `manual-approval.yml` run for each individual issue (`concurrency.group: manual-approval-issue-<N>`).
- Each run pauses independently on `approve-and-invite` (`environment: invitation-approval`) and sets `run-name: "Manual approval: issue #<N>"`.
- Approving one run authorizes **only** that single `issue_number`; other open issues wait in their own independent approval runs.
- Rejecting an approval leaves the issue open, sends no invitation, and stops reconciliation from automatically spamming a new approval request unless re-dispatched by a maintainer. If you do not intend to revisit a rejected request, close the issue so it does not become eligible if `JOIN_MODE` is later switched to `AUTO`.
- If an approval is abandoned or times out (GitHub Actions waits up to 30 days by default before cancelling a waiting deployment), the issue remains open and discoverable for reconciliation or manual re-dispatch.

