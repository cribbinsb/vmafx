---
paths:
  - scripts/ci/release-pr-exempt.sh
  - .github/actions/release-pr-exempt/action.yml
  - scripts/ci/tests/test-release-pr-exempt.sh
  - scripts/release/tests/test-rollover-changelog-fragments.sh
invariant: Exempt = `release-please--` head ref AND (bot OR PAT author, release-please files only); exits 0; six gates consult it.
area: release
---
<!-- markdownlint-disable MD013 MD060 -->
# release-pr-exempt.sh invariants (ADR-1151)

- Predicate = `release-please--` head ref **AND** (bot author **OR** PAT
  author whose diff touches release-please files only). Never relax
  it to head-ref-only: six gates it disarms = required contexts, so
  head-ref-only test would let anyone skip them by naming branch
  `release-please--anything`.
- PAT-author path (ADR-1388): when release-please runs in PAT mode and the PR
  is authored by a human account, exemption additionally requires the diff to
  touch release-please files only (manifest, config, changelog, coordinated
  version markers); any other changed file keeps the gates armed.
- Always exits 0, communicates through `exempt=true|false`. Gate
  consuming it must use step-level `if:` so job still **reports**.
  Skipping whole job makes check *absent*; since ADR-3293 absent owed
  check fails aggregator.
- Only six authoring-discipline gates may consult it: Deliverables
  Checklist, Doc-Substance Gate, `docs/state.md` Gate, Silent-Revert Guard,
  DCO Sign-off, FFmpeg-Patches Surface Sync. local pre-push mirror of Deliverables Checklist
  (`scripts/git-hooks/pre-push-pr-body-lint.sh`) consults it too, so pushing
  release-branch changelog cut is not blocked by gate CI would skip.
  `Release Script Contract` and `ADR Collision Guard` stay armed on
  release PRs. Former = gate proving cut ran; also runs
  `tests/test-release-pr-exempt.sh`, so exemption's own test can never
  be skipped by exemption.
- PAT-author allow-list holds every path
  `scripts/release/rollover-changelog-fragments.sh` writes; new file in
  rollover = new line in `is_allowed_release_path`, same PR. Test T21 in
  `scripts/release/tests/test-rollover-changelog-fragments.sh` feeds real
  rollover's changed paths into script. Exact file only, never
  `.config/lint-exceptions.d/*`. Cut runs `make docs-render` -> `docs/state.md`
  and `docs/state.d/[!_]*.md` listed too (ADR-3668); guide `_README.md` not.
  State path in diff needs `docs/state.md` + `CHANGELOG.md` in same diff: merge
  queue replays ledger only with rendered file (`renders_ledger`).
- New gate added to aggregator's `required` array must be checked against
  release PR's shape (`.release-please-manifest.json` + coordinated
  version-marker diff, and rendered-changelog body) before promoted.
- The six gates in `rule-enforcement.yml` consume the script through the
  composite action `.github/actions/release-pr-exempt` (step id `release_pr`,
  output `exempt`) — audit C2-12, #3078. A new gate keeps the step shape
  (`- name: Detect a machine-generated release PR` + `id: release_pr` +
  `uses:`) rather than re-inlining the script call; `check_composite_actions.py`
  lints the action, and the step-level `if:` rule above still applies.
