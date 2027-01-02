<!-- markdownlint-disable MD013 MD041 MD060 -->

# ADR-3668: A state ledger change is one fragment file, applied at landing

- **Status**: Accepted
- **Date**: 2026-12-24
- **Deciders**: lusoris
- **Tags**: `ci`, `docs`, `process`
- **Supersedes**: Partially supersedes [ADR-0165](0165-state-md-bug-tracking.md) (only where a pull request records the change: a fragment file instead of a direct edit)

## Context

[ADR-0165](0165-state-md-bug-tracking.md) makes every pull request that opens, closes or rules out a bug update `docs/state.md` in the same change. Each such pull request inserted an `_Updated:` line near the top and a row at the top of a table, so any two of them edited the same lines. On 2026-12-24, 14 of 17 conflicting contributor pull requests conflicted only there. [ADR-2197](2197-render-generated-docs-at-landing.md) already removed this class of conflict for the changelog, the ADR index and the rebase notes: a pull request adds a fragment and the render job writes the shared file. `docs/state.md` was left out.

## Decision

A state change is a new file `docs/state.d/<slug>.md` that names its section, carries exactly one table row and optionally one `_Updated:` line. `replaces: <bug id>` moves or updates a row that the ledger already holds; `old-row:` carries a digest of that row's text, and the lint and the render refuse the fragment when the row has changed since. `scripts/docs/state_fragments.py` applies the fragments in the landing order of `scripts/docs/fragment-order.py` as part of `make docs-render`, so the render-only pull request of [ADR-3295](3295-render-only-pull-request.md) carries the result.

The render **deletes** the fragments it applied. A pull request runs `--lint`, which applies the pending fragments to a copy of the ledger and runs `scripts/ci/check-state-md-rows.sh` on the result, so a bad fragment fails before it lands. The required `Markdown Lint` job renders the pending fragments in its own checkout and lints the resulting `docs/state.md`, so a row with a Markdown fault fails there and not in the render-only pull request. The lint also runs in a shallow clone, where the landing order cannot be read: it then applies each fragment after the one that wrote the row it replaces, and says so. The render needs the full history and refuses without it. Direct edits of `docs/state.md` stay accepted.

Every check that reads rows of the ledger reads one shared view, `ledger_view()` in `scripts/docs/state_fragments.py`: the ledger with the pending fragments applied. A row that waits as a fragment counts, a replaced row does not, and a row that breaks another contract fails in the pull request that adds it. `scripts/docs/tests/test_state_ledger_readers.py` refuses a new script that names the file without a recorded reason.

The ledger is edited by hand too, so a change to it does not mark a render. `scripts/ci/check_render_on_master.py` counts a commit as a render when it deletes a fragment, changes `docs/state.md` and touches nothing but rendered files. The deliverables gate accepts such a diff only when the ledger equals the base ledger with the base fragments applied.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Fragments, consumed at render (chosen) | No shared line between pull requests; the ledger stays the one page and keeps its hand edits; rows that are removed stay removed | A row is not on the ledger page until the render lands | Chosen |
| Fragments kept forever, ledger generated from them like `CHANGELOG.md` | One direction of truth; no deletions | About 1800 existing rows would have to become files; open pull requests that edit the ledger directly would break; rows that are rolled off or edited by hand would come back | Breaks the open pull requests |
| `merge=union` driver for `docs/state.md` | No new format | GitHub does not apply custom merge drivers when it computes mergeability; a union merge keeps both sides of a moved row | Does not remove the conflict where it happens |
| Keep direct edits, resolve with `scripts/dev/resolve-state-md-conflict.py` | Already exists ([ADR-1383](1383-state-md-three-way-conflict-resolver.md)) | Every contributor has to run it after each landing | The conflict still occurs |

## Consequences

- **Positive**: two pull requests that add entries merge without a conflict. A wrong section, a wrong cell count, a second row for one id and two moves of one row fail in the pull request. An update of a row never overwrites a newer version of it: the digest no longer matches and the message prints the current one.
- **Negative**: between landing and render a new row is only in `docs/state.d/`. Two pull requests whose fragments replace the same id, or add the same new id, can both be green and merge cleanly. `--lint` then fails on master and in every open pull request, and the render stops, until one fragment is corrected or removed. A direct edit that changes or removes a row a pending fragment replaces does the same. The checks that read the view and the required `Markdown Lint` job, which renders before it lints, turn red with it. An edit of another change's pending fragment satisfies the touch check of [ADR-0334](0334-state-md-touch-check-ci-gate.md); a review has to see that. `--lint` does not check Markdown style; the `Markdown Lint` job does.
- **Neutral / follow-ups**: the first-release disposition table has no fragment form. Direct edits can be refused once the open pull requests that carry them have landed.

## References

- [ADR-0165](0165-state-md-bug-tracking.md), [ADR-0334](0334-state-md-touch-check-ci-gate.md), [ADR-2197](2197-render-generated-docs-at-landing.md), [ADR-3295](3295-render-only-pull-request.md).
- Source: maintainer task of 2026-12-24 (paraphrased): pull requests must stop conflicting on `docs/state.md`; a state entry becomes one new file per change.
