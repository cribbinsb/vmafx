## Issue #3875 research-digest shape check (2026-12-22)

If rebasing changes `scripts/ci/deliverables-check.sh`, preserve the single head-checked direct-child `docs/research/NNNN-*.md` candidate for both ADR-0108 checkboxes. Keep the validator's Git-shim sentinel lookup and the deleted, nested, wrong-shape, missing-digest, valid-ticked, and local-validator fixtures in `scripts/ci/tests/test_deliverables_matrix_record.py` aligned; then rerun that focused suite and `bash scripts/ci/test-validate-pr-body.sh`. No generated files are included.
