---
paths:
  - scripts/ci/test-classify-dependency-pr.sh
  - scripts/ci/tests/test_cuda_pin_single_source.py
  - renovate.json
  - scripts/ci/tests/test_renovate_file_patterns.py
  - docs/development/dependency-bot.md
  - scripts/ci/tests/test_renovate_review_hold.py
  - scripts/ci/test_git_fixture_isolation.py
  - scripts/ci/test_fail_closed_ci.py
invariant: Mend Renovate GitHub App (ADR-0387) reads in-tree renovate.json; dependabot.yml stays disabled.
---
# Renovate dependency-update bot (ADR-0363)

## Dependency-update bot: Renovate, not Dependabot (ADR-0363)

Fork uses **Mend Renovate** as GitHub App (ADR-0387), not self-hosted.
App reads in-tree [`renovate.json`](../../renovate.json) and opens grouped
dependency-update PRs on configured weekday schedule.
`.github/dependabot.yml` has been removed, content archived as
`.github/dependabot.yml.disabled`.

On upstream sync:

- If Netflix adds `dependabot.yml`, **never** restore it — merge content
  into `dependabot.yml.disabled` for reference only. Fork's dependency-update
  bot is Renovate; running both simultaneously causes duplicate PRs.
- `renovate.json` is fork-local; Netflix upstream will never ship it. It is
  safe from upstream conflicts.
- Operator playbook is
  [dependency-bot.md](../../docs/development/dependency-bot.md).

## Renovate (ADR-0363) supersedes Dependabot

Note: pin updates to `codeql-action/upload-sarif` now arrive via Renovate
(grouped with other GitHub Actions minor+patch bumps), not Dependabot.

## CI Python interpreter group (ADR-3312)

`setup-python` `python-version:` pins: not `github-actions` manager's;
package rule disables dep `python` there. Owner: `custom.regex` manager,
together with `PYTHON_CI_VERSION`, group "CI Python interpreter", `<3.15.0` until
1.0.0. Fixture: `PythonCiVersionGroup` in
`scripts/ci/tests/test_renovate_file_patterns.py`.

## Python, CUDA and chart image rules

- Python group rules list `poetry` beside `pep621`: Renovate reads
  `pyproject.toml` dependencies with `poetry`. Without it floor and lock split
  over two PRs, lock job red.
- `python/requirements.txt` stays out of `ignorePaths`: copy of
  `python/pyproject.toml` floors, single-source gate red when one moves alone.
- `nvidia-cuda-redist` has own group; needs coupled pins by hand.
- `helm-values`: images with empty tag disabled; empty tag = `v<Chart.AppVersion>`.
- `api/vmafx-platform.toml` generates chart values: image tag there needs custom
  manager plus one group with `helm-values` copy. Collector tag has both.
- Fixtures: `CoupledPinGroups` in
  `scripts/ci/tests/test_renovate_file_patterns.py`.

## Review label: manual-review, never hold

Reviewed package rules (`automerge: false`) set `manual-review` through `addLabels`.
Never set `hold` in `renovate.json`: landing tools treat `hold` as stop, so every
update of that group parks. Fixture:
`ReviewedRulesCarryReviewLabel` in `scripts/ci/tests/test_renovate_review_hold.py`.
