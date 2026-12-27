## Pelorus mirror re-pinned to v0.4.2 (2026-12-24)

`chore/pelorus-v042-repin`, ADR-3332 status update. The mirror moves from v0.4.1
(`33b4a625cad64a7e9ca14f6db06eb91ba8f56663`) to v0.4.2
(`f680a4d19e82c439e9aafcd7850cd3e153706b28`); the interop ABI stays 1.5.

- On a conflict keep `PELORUS_VENDOR_SHA` at the v0.4.2 commit, run
  `scripts/sync-pelorus-interop.sh --update <pelorus checkout>`, then the check
  without `--update`. Never merge the vendored files by hand.
- `core/test/test_pelorus_interop.c` has no clang-tidy or Semgrep exception any
  more. Do not bring back its rows in `.config/lint-exceptions.d/`, the
  `exclude:` list in `.semgrep.yml`, or its entry in `.standards.yaml`. A new
  finding in the file is fixed in Pelorus.
