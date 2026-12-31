---
paths:
  - scripts/ci/tidy-ratchet.py
  - scripts/ci/tidy-baseline-*.json
  - scripts/ci/tests/test_tidy_ratchet.py
  - scripts/ci/tests/test_tidy_scoped_write.py
invariant: `tus` is derived from `measured_sources`; a baseline whose stored count disagrees fails closed.
area: tidy
---
<!-- markdownlint-disable MD013 MD060 -->
# Tidy ratchet `tus` count invariant

- A baseline's `tus` is always `len(measured_sources)`.
- `Measurement.tus` is a derived property; full and scoped writers serialize the
  source-list length, including source additions and deleted-source drops.
- `Measurement.from_json` rejects a baseline whose stored `tus` disagrees with
  `measured_sources`.
- `test_every_checked_in_baseline_counts_its_measured_sources` checks every
  committed `scripts/ci/tidy-baseline-*.json`; update counts only by
  regenerating or via a guarded scoped write, never by hand-editing warnings.
