# State fragments

A pull request that opens, closes or rules out a bug adds **one new file** in
this directory, `docs/state.d/<slug>.md`, instead of editing
[`docs/state.md`](../state.md). Two pull requests that each add a file cannot
conflict with each other ([ADR-3668](../adr/3668-state-ledger-fragments.md)).

## Format

A header block, an optional `_Updated:` line and exactly one table row:

```markdown
---
section: closed
replaces: T-EXAMPLE-LEAK-2026-12-24
old-row: 3f1c0a9b27de
---

_Updated: 2026-12-24 (the example leak is fixed)._

| **T-EXAMPLE-LEAK-2026-12-24** — the example leaked a handle | Fixed; `test_example.py` | [ADR-3668](adr/3668-state-ledger-fragments.md) | `fix/example-leak` | 2026-12-24 | closed |
```

| Key | Value |
| --- | --- |
| `section` | `open`, `closed`, `not-affected`, `deferred-dataset` or `deferred-trigger` |
| `replaces` | The id of a row already in `docs/state.md`. The render removes that row and puts yours in `section`. Required when your row's own id already has a row. |
| `old-row` | Required with `replaces`: twelve hex digits that identify the text of the row you replace. Leave the key out and run the check below; it prints the value. |

- The row opens with a bug id (`T-...`, `T<n>-<n>` or `Netflix#<n>`) and has as
  many cells as the header of its section in `docs/state.md`. The live list
  under `Open bugs` has no header; its rows have six cells: id and symptom,
  evidence, source, branch or PR, date, status. A row you replace may keep the
  number of cells it has, as long as it stays in its section; if that number
  differs from the first table there, the row also stays at its place. Write a
  literal pipe as `\|`.
- Relative links are written as seen from `docs/`, because the row ends up in
  `docs/state.md`.
- Name the file after the change, for example `example-leak-closed.md`, with
  ASCII letters, digits, `.`, `_` and `-`. Do not reuse the name of an earlier
  fragment: the order of application follows the first commit that added a name.
  A name that starts with `_` is refused; only this page has one.
- If the check says that the row changed since the fragment was written, another
  change updated it first. Read the row in `docs/state.md`, carry over what
  still holds, then set the printed `old-row`.
- A fragment that leaves the ledger as it is fails the check. Delete it.
- One change that touches two rows adds two files.
- To change a fragment that has not rendered yet, edit that file.
- The first-release disposition table has no `section` value; edit
  `docs/state.md` for it.

## Check

```bash
python3 scripts/docs/state_fragments.py --lint
```

This applies every pending fragment to a copy of the ledger and runs
`scripts/ci/check-state-md-rows.sh` on the result. Pre-commit and the pull
request checks run the same command. It does not check Markdown style. The required
`Markdown Lint` job does: it renders the pending fragments in its own checkout
and lints the resulting `docs/state.md`. To see such a finding before you push,
commit the fragment, then render and lint in a separate worktree. Your own
checkout, with any other uncommitted change in it, stays as it is:

```bash
(
  set -e
  repo="$(git rev-parse --show-toplevel)"
  tree="$(mktemp -d)"
  git worktree add --detach "$tree"
  trap 'cd "$repo" && git worktree remove --force "$tree"' EXIT
  cd "$tree"
  python3 scripts/docs/state_fragments.py --write
  npx --yes markdownlint-cli2 docs/state.md
)
```

The render needs the full history. In a shallow clone, run
`git fetch --unshallow` first.

Checks that read rows of the ledger (the Metal report mapping, the parity gate
contract, the hardware needs page and others) read it with the pending fragments
applied, through `ledger_view()` in `scripts/docs/state_fragments.py`.

## Render

`make docs-render`, run by the render job after pull requests land, applies the
fragments oldest first and deletes them. A pull request never renders. Until
then the row is readable here and not yet on the ledger page.
