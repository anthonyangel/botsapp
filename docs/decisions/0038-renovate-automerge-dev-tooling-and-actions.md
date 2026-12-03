# 0038 — Renovate platform-automerges dev tooling and GitHub Actions minor/patch bumps; CI is a required check on `main`

**Status:** Decided and implemented (2026-12). Changes parts of [0020](0020-renovate-dependency-management.md)
("No automerge anywhere yet", and the automerge item under *Not decided here*) and of
[0022](0022-renovate-tidy-and-waha-pin-fix.md) (Python dev tooling no longer rides in the one
"Python dependencies" PR). Everything else in both stands.

## Context

0020 deferred automerge until `main` had required status checks; it had none (no branch
protection, no rulesets), and the repo's "Allow auto-merge" setting was off. Most weekly Renovate
PRs are low-risk bumps to tools that never ship in the image (pytest, ruff, ty, …) or to pinned
GitHub Actions, and CI fully exercises both: a bad linter/type-checker/test-runner or action
release fails the very check that would gate the merge.

## Decision

- **Platform automerge** (`platformAutomerge: true`, `automergeType: 'pr'`): Renovate turns on
  GitHub's native auto-merge on the PR, and GitHub merges it once required checks pass. Renovate
  never merges by itself, and nothing merges without green CI.
- **What automerges:**
  - **Python dev tooling**, minor and patch — the `[project.optional-dependencies] dev` extra
    (`pytest`, `pytest-asyncio`, `pytest-mock`, `pytest-cov`, `aresponses`, `ruff`, `ty`), matched by
    depType (`project.optional-dependencies`, plus `dependency-groups` should the extra ever move
    there). Split out of the "Python dependencies" group into its own "Python dev tooling" PR, so a
    runtime bump never rides an automerge.
  - **GitHub Actions**, minor, patch and digest — the existing "GitHub Actions" group. Majors move to
    a separate "GitHub Actions (major)" group that is reviewed by hand.
- **Unchanged / never automerged:** runtime Python deps, Python majors, the MCP stack
  (`fastmcp`/`mcp`), the Python interpreter, Docker base images, WAHA, lock-file maintenance.
- **Required check:** a repository ruleset ("main: required CI") on the default branch requires the
  `lint, typecheck, test` job from `ci.yml` (from GitHub Actions). Not strict (no "up to date with
  base" requirement — Renovate rebases on conflict anyway). Repository admins can bypass, so the
  maintainer's direct pushes and emergency merges still work. The renovate-config validator job is
  not required — it only runs on PRs touching the Renovate config.
- **Repo setting:** "Allow auto-merge" turned on (`allow_auto_merge`), which GitHub needs before
  anyone (Renovate included) can enable auto-merge on a PR.

The ruleset and repo setting were applied with `gh api` on 2026-12-03; they live in GitHub, not in
the repo.

## Not verified yet

No automerged Renovate PR has run end to end. The `RENOVATE_TOKEN` needs pull-requests write
(already required by 0020) to enable auto-merge; if Renovate ends up on the `GITHUB_TOKEN` fallback
([0021](0021-renovate-token-fallback.md)), the PR opens but CI won't trigger on it, so it will sit
un-merged rather than merge unchecked.
