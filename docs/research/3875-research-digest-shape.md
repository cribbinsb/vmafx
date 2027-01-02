# Research-3875: Ticked deliverables must reference surviving research digests

- **Status**: Active
- **Workstream**: ADR-0108
- **Last updated**: 2026-12-30

## Question

Can the ADR-0108 deliverables gate accept a deleted research digest or a file
nested below a numbered research directory as proof of the Research digest or
Decision matrix deliverables?

## Sources

- Issue [#3875](https://github.com/vidiko/vmafx/issues/3875)
- Review comments on PR #3859
- [`scripts/ci/deliverables-check.sh`](../../scripts/ci/deliverables-check.sh)

## Findings

Both false positives come from matching only the diff path list:

- `git diff --name-only` includes deletions, so a deleted digest keeps its path
  in the list.
- The old `^docs/research/[0-9]+-` match accepted nested paths such as
  `docs/research/123-notes/data.txt`.

The existing ADR path already checked that its blob exists at the head
revision; the research-digest path did not.

## Decision

Use one research-record candidate for both checkboxes. A changed path counts
only if it is a direct child named `docs/research/NNNN-*.md` and resolves to a
blob at the proposed head. Keep the ADR alternative unchanged. The local
PR-body validator's Git shim resolves its sentinel head for this lookup, as it
does for the ADR lookup. This repairs the existing ADR-0108 contract; it does
not add or change a deliverable policy, and no ADR is needed for this
one-way bug fix.

## Verification

```bash
python -m unittest scripts.ci.tests.test_deliverables_matrix_record -v
bash scripts/ci/test-validate-pr-body.sh
```

The regression cases fail against the original gate: deleted, nested, and
wrong-shape research paths exit 0 for ticked boxes. With the fix, those shapes
are refused for Research digest and Decision matrix, while a valid direct-child
digest continues to pass, including through the local validator.

## Related

- Issues: #3875
- PRs: #3859
