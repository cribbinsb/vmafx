---
paths:
  - scripts/ci/tidy_baseline.py
  - scripts/ci/tidy-ratchet.py
  - scripts/ci/tidy-baseline-*.json
  - scripts/ci/check-tidy-coverage.py
  - scripts/ci/tidy_changed_route.py
  - scripts/ci/praetor_tidy_coverage.py
  - scripts/ci/tests/test_tidy_ratchet.py
  - scripts/ci/tests/test_tidy_scoped_write.py
  - scripts/ci/tests/test_check_tidy_coverage.py
  - scripts/ci/tests/test_tidy_changed_route.py
  - scripts/ci/tests/test_praetor_tidy_coverage.py
invariant: `tus` derives from `measured_sources`; every baseline reader rejects a missing or malformed source list.
area: tidy
---
<!-- markdownlint-disable MD013 MD060 -->
# Tidy ratchet `tus` count invariant

- A baseline's `tus` is always `len(measured_sources)`.
- `Measurement.tus` is a derived property; full and scoped writers serialize the
  source-list length, including source additions and deleted-source drops.
- `Measurement.from_json` rejects a baseline that omits `measured_sources`,
  whose list is not made of non-empty source-path strings, or whose stored
  `tus` disagrees with its length; a scoped write therefore refuses an invalid
  baseline instead of retaining a stale count.
- Every baseline reader (coverage, changed-file routing and praetor rendering)
  validates through `tidy_baseline.load_measured_sources`; it fails closed on a
  missing or malformed list instead of treating it as empty.
- `test_every_checked_in_baseline_counts_its_measured_sources` checks every
  committed `scripts/ci/tidy-baseline-*.json`; update counts only by
  regenerating or via a guarded scoped write, never by hand-editing warnings.
