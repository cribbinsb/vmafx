---
paths:
  - scripts/ci/check-aggregator-names.sh
  - scripts/ci/tests/test-check-aggregator-names.sh
  - scripts/ci/required_aggregator_harness.py
  - scripts/ci/aggregator_restart.py
  - scripts/ci/tests/test_aggregator_restart.py
  - scripts/ci/test_go_workflow_contract.py
  - scripts/ci/tests/test_required_release_legs.py
  - scripts/ci/tests/test_aggregator_absent_fails.py
  - scripts/ci/tests/test_aggregator_event_scope.py
invariant: `required` list = `# required-aggregator` markers; one reporter per required name; contract suites share one harness.
area: gates
---
<!-- markdownlint-disable MD013 MD060 -->
# Required aggregator: check names and the shared harness

## check-aggregator-names.sh invariants

- Gates 1:1 parity between required status checks declared in
  `.github/workflows/required-aggregator.yml` (`const required = [...]`) and
  `# required-aggregator` markers on `name:` fields across workflow files.
- Enforced locally via `make lint-sh` and pre-commit hook `check-aggregator-names`.
- Display names must stay concise ($\le 30$ chars) per `docs/development/ci-job-names.md`.

## Workflow coupling

| Script | Workflow lane(s) that invoke it | What couples them |
| --- | --- | --- |
| `check-aggregator-names.sh` | `check-aggregator-names` pre-commit hook; `rule-enforcement.yml` — `Required check names have one reporter each (ADR-1259)` (gate + `tests/test-check-aggregator-names.sh`) | Two invariants: aggregator's `required` list equals `# required-aggregator`-marked names; each required name is reported by exactly one job (aggregator keeps only newest run per name, so shared name lets one job mask other's failure — `Windows MSVC+CUDA`, fixed 2026-09-19). `job_names()` skips everything under `steps:` key and workflow's top-level `name:`; change that parser and fixture test together. new lane must not reuse required name. |

| Script | Workflow lane(s) that invoke it | What couples them |
| --- | --- | --- |
| `required_aggregator_harness.py` | Shared by `test_go_workflow_contract.py` and `test_sycl_tidy_workflow_contract.py` | Owns one Node.js driver for executing embedded aggregator against synthetic check results. Keep both contract suites on this harness so polling-time simulation and result decoding cannot drift. |
| `test_go_workflow_contract.py` | `rule-enforcement.yml` — `Verify Go required-check contract` | Uses shared aggregator harness for Go pass/fail outcomes; guards ready-event coverage and step-level `go_checks` routing; pins early, non-mutating `go fix -diff ./...` gate and matching Make targets. Keep it before authoring exemptions (ADRs 1238 and 1338). |

## Owed contexts must succeed (ADR-3293)

- Every evaluated required name must report `success` on head SHA. Absent,
  skipped, neutral or cancelled = failure (`never reported on SHA ...` /
  `owed context must succeed`).
- Exactly three named exemptions, each absent-or-skipped only, failure never
  exempt: tier `notOwed` (ADR-2169, tier decision = in-run change detector),
  `pullRequestOnly` on push/dispatch, hardware lane with switch off.
- No other exemption. Do not bring back head-ref `mustReport` list or
  absent-means-pass fallthrough.
- `tests/test_aggregator_absent_fails.py` runs embedded script;
  `AGGREGATOR_UNDER_TEST=<copy>` runs same cases against another copy
  (planted proof: pre-ADR-3293 aggregator fails 9 subtests).
- `tests/test_aggregator_event_scope.py` exercises event/suite scoping and ADR-3539 checks (`.github/AGENTS.d/required-aggregator.md`) via `required_aggregator_harness.py`.

## Restart after one pass (ADR-3669)

- `aggregator_restart.py`: starts newest aggregator run of head again; never
  reports verdict, never posts check run or status.
- Newest = highest run id, not last started: measured on #3808, repeated older
  green run did not displace newer red one.
- Newest run by a draft (`DRAFT_STEP` failed): left alone, older run not rerun
  either (result would not count). Way out = edit of ready pull request.
- Sibling active = its newest run per path active, in workflow script and in
  `aggregator_restart.py` alike. Change both together. Restart also counts run
  per path that started last. Workflow script only: any older active run counts
  while a required check runs.
- Eligible = any open non-draft pull request with the commit, not only the one
  of the run's branch. `commits/{sha}/pulls` misses fork heads: not usable.
- Sweep share count = power of two: changing pull-request count skips no head.
- Catch `API_ERRORS` of this module (with `TierError`), not `ci_escalate`'s.
- Loop guard, `workflow_run`: restart only if a sibling `updated_at` >=
  aggregator `run_started_at`. Sweep: that, or run judged nothing. `MAX_ATTEMPTS` bounds both. Drop none.
- Marker is positive: `JUDGED_STEP` ran = verdict given. Broken-off run has no
  marker, sweep takes it. New final `core.setFailed` in script sets `judged`.
- List longer than `ci_tier.MAX_PAGES` pages = error, never a short list.
- `DRAFT_STEP`, `VERDICT_STEP`, `JUDGED_STEP` = step names in
  `required-aggregator.yml`; `JUDGED_STEP` stays last. Test pins all three.
- `_embedded_script` cuts script at dedent: steps may follow verdict step. Other
  suites reuse it, no own split.

## Release legs (ADR-1687)

- `Tester Image`, `Windows Tester Zip` and `Release Dry Run` sit in `required`,
  `strictMustReport` and `delayedStrictDependencies` together; each gate needs
  last pull-request job of its chain (`build`, `verify`, dry-run plan plus
  its three groups). `Release Dry Run` is also in `pullRequestOnly` (13 names): on
  non-pull-request run it may be absent or skipped, never failed, because
  `release-dry-run.yml` has no push trigger.
  A dependency name aggregator waits on must stay unique across workflows:
  that is why two tester `validate` jobs are not called `Validate source`.
  `tests/test_required_release_legs.py` plants each removal and executes
  aggregator for pull request and push.
- `required_aggregator_harness.py` strips whole-line `//` comments from
  `required` block before it reads names, as `check-aggregator-names.sh`
  does. Without that, apostrophe in comment silently drops every later name
  from synthetic check list, and test of such name passes or fails for
  wrong reason. `event` argument selects `pull_request` or `push`.
