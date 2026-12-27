<!-- markdownlint-disable MD013 MD041 MD060 -->
# ADR-3672: A pull request may enter the merge queue without being up to date with master

- **Status**: Accepted
- **Date**: 2026-12-26
- **Deciders**: lusoris
- **Tags**: security, governance, ci

## Context

The master ruleset asked for two things that check the same risk. The rule "require branches to be up to date before merging" (`strict_required_status_checks_policy`) refused a pull request whose branch was behind `master`. The merge queue then built the pull request on top of the current `master` and ran the required check again.

With many ready pull requests the first rule cost a full CI run per landing and branch: each merge put every other ready branch behind, and each update started its CI again. On 2026-12-26 the merge of #3928 did this to #3650 and #3434.

## Decision

The rule is off: `.github/repository-security-policy.json` declares `strict_required_status_checks_policy` as `false`, and the live ruleset has the same value. The merge queue, its `ALLGREEN` grouping, the required check `Required Checks Aggregator` and every other rule stay unchanged.

This amends ADR-1252 and ADR-3313 in one point: a branch no longer has to be up to date before it enters the queue.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Keep the rule and land in batches | No settings change | Every batch still updates and retests each branch; one late or red branch holds the batch | Same tests twice for one result |
| Remove the merge queue, keep the rule | One place that tests | Pull requests land one at a time, each after its own update and CI run | Slower than today |
| Turn the rule off, keep the queue (chosen) | Each branch is tested once, and the merged result once in the queue | A clash with a newer `master` shows up in the queue instead of on the branch | - |

## Consequences

- **Positive**: a merge no longer invalidates the CI runs of the other ready pull requests.
- **Negative**: a pull request that clashes with a newer `master` fails in the queue, which takes a queue run. Scorecard may rate the branch protection lower, because it reads this rule on its own. In the queue the aggregator does not ask for the checks that only run on a pull request. Those that compare with `master` (Silent-Revert Guard, ADR Collision Guard, the `docs/state.md` gate and FFmpeg-Patches Surface Sync) therefore keep the result from the head they last ran on; a duplicate ADR number is still caught by Pre-Commit in the queue.
- **Release cut**: with the rule on, the base of a release pull request was the commit the release was cut on. Now it can be older, so the leg check of `Release Script Contract` ([ADR-2198](2198-windows-sycl-leg-and-cut-check.md)) alone no longer covers the real one. `Standards & Invariant Verification Gate`, which every queue run owes, therefore runs `check-candidate-legs.py` again for the queue's own base when the release manifest changes. `Release Dry Run` does not run in the queue either; it is now one of the listed legs, so a cut also needs a full green dry run on that commit. Outside a cut, a stale dry run of a release-input change stays possible until the weekly run or the next cut.
- **Neutral / follow-ups**: a branch is still updated to resolve a conflict. If the merge queue is ever removed, this rule must come back in the same change; `scripts/dev/tests/test_repository_security.py` fails when the declared queue or the required check is missing.

## References

- Operator decision `vmafx-master-up-to-date-rule-off-20261226` (2026-12-26; paraphrased): turn the up-to-date rule off and leave the merge queue and the required check list as they are.
- [ADR-1252](1252-solo-maintainer-declared-bypass.md), [ADR-3313](3313-solo-ruleset-zero-reviews.md).
- [Repository security enforcement](../development/repository-security.md), section "Merge requirements".
