<!-- markdownlint-disable MD013 MD025 MD060 -->
# ADR-3657: Route merge_group events through the CI impact planner

- **Status**: Accepted; supersedes in part [ADR-3556](3556-merge-queue-merge-group.md) (Decision bullet 2, the impact-plan half; the CI tier stays full)
- **Date**: 2026-12-06
- **Deciders**: Project maintainer
- **Tags**: ci, fork-local

## Context

Merge-queue `merge_group` runs ([ADR-3556](3556-merge-queue-merge-group.md)) execute the full impact plan (`event-not-routed:merge_group`), so every queued merge group builds and tests every surface even when the group changes only documentation; `scripts/ci/plan-ci-impact.py` already bounds `push` events by their exact `before..head` diff with an ancestor check ([ADR-1140](1140-ci-impact-planner.md)).

## Decision

Route `merge_group` like a push in `scripts/ci/plan-ci-impact.py` and pass the group base in every workflow planner step:

- Diff `merge_group.base_sha..merge_group.head_sha`; a base that is not an ancestor of the head runs the full plan (`non-linear-merge-group`), an absent or zero base runs the full plan (`base-unavailable`), and every other fail-closed rule (delete, rename, copy, unknown path, over-large diff, CI-authority file, and [ADR-1700](1700-tester-selectors-own-paths-only.md) `own_paths_only` handling) applies unchanged.
- Pass `${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha || github.event.before }}` as the base of every workflow step that runs `scripts/ci/plan-ci-impact.py`, given in the step's `BASE_SHA`, or once in the workflow-level `env` as `IMPACT_BASE` where per-step text would take a file past the 64 KiB workflow size bound (`scripts/ci/check-workflow-size.py`); `tests-and-quality-gates.yml` does that for its eight planner steps, and `MergeGroupBaseWiring` resolves step, job and workflow `env` the way the runner does.
- Keep the CI tier for `merge_group` at `full` (`scripts/ci/ci_tier.py`), so every owed required context still reports; impact-gated jobs report through their existing reporter jobs exactly as on a push.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| (a) Route by the group's `base..head` diff with the ancestor check | Narrow merge groups build and test only impacted surfaces while failing closed to the full plan on any non-linear, missing, or non-additive diff | Every planner step in `.github/workflows/*.yml` must pass `github.event.merge_group.base_sha` | Chosen |
| (b) Keep the full plan on every group | No new routing or workflow wiring | Every group pays the runner and queue cost of every surface, even on docs-only changes | Every group pays for every surface |
| (c) Also move `merge_group` to the `light` CI tier | Shorter queue runs on broad changes | Skips the `full`-tier required contexts that `Required Checks Aggregator` owes on a merge group | Omits owed `full`-tier checks before landing on `master` |
| (d) Plan from the last queued pull request's own diff | Smaller diff when multiple pull requests share a group | Misses changes introduced by earlier pull requests in the same group | Unsound when a merge group batches multiple pull requests |

## Consequences

- **Positive**: A docs-only or narrow merge group builds and tests only its selected surfaces while gate jobs continue to report every required status context.
- **Negative**: A planner fault on `merge_group` can now narrow a merge-queue run, so the fail-closed rules carry the safety; the tests in `scripts/ci/tests/test_ci_impact.py` (`GitIntegration` and `MergeGroupBaseWiring`) pin them.
- **Neutral**: `push` and `pull_request` routing are unchanged, and `scripts/ci/ci_tier.py` stays unchanged.

## References

- [ADR-1140: Route required CI work by measured impact instead of pre-declared path filters](1140-ci-impact-planner.md).
- [ADR-3556: Trigger required checks and aggregator on merge-queue merge_group events](3556-merge-queue-merge-group.md).
- [ADR-3610: Admit fork pull requests to the merge queue at the reviewed head](3610-queue-fork-admission-reviewed-head.md).
- `scripts/ci/plan-ci-impact.py` and `scripts/ci/tests/test_ci_impact.py`.
- Source: maintainer decision (paraphrased; vmafx-merge-group-impact-adr3556-20261205, 2026-12-05, merge-group impact routing): route merge_group by the group's own base..head diff with the push ancestor check and fall back to the full plan on any doubt.
