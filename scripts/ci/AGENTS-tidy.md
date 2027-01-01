<!-- GENERATED (`make docs-fragments-write`); do not hand-edit. -->
# Tidy: `scripts/ci/` agent invariants

Static analysis + lint: clang-tidy ratchet + lanes, cppcheck, native lint,
assertion density.

Parent index: [AGENTS.md](AGENTS.md).

Generated index. Match touched paths against `Touching`; read each matching
page first (none -> skip). Text above table binds every file. `Touching`
relative; leading `/` = repo root. New invariant -> `AGENTS.d/` page
([how](../../docs/development/agents-index.md)).

## Topic pages

| Touching | Read first | Invariant |
| --- | --- | --- |
| `assertion-density.sh`, `tests/test-assertion-density.sh`, `assertion-density-exempt-paths.txt` | [assertion-density](AGENTS.d/assertion-density.md) | Every non-mirror C source is scanned; exact-path exemptions are validated and stale-checked; no copyright-name filter. |
| `write_cppcheck_posix_model.py`, `cppcheck-public-entrypoints.cfg`, `tests/test_cppcheck_posix_model.py` | [cppcheck](AGENTS.d/cppcheck.md) | Both cppcheck paths load generated POSIX model, `--check-level=exhaustive` and public-entrypoint cfg. |
| `lint-configured.py`, `write-compile-commands.py`, `tests/test_lint_configured.py`, `tests/test_write_compile_commands.py` | [native-lint](AGENTS.d/native-lint.md) | `make lint-c` lints exactly Ninja's configured commands, every variant, `--warnings-as-errors=*`; exporter fail-closed. |
| `gen-sycl-compile-commands.py`, `clang-tidy-sycl.sh`, `test_sycl_tidy_workflow_contract.py`, `tests/test_*sycl*.py` | [sycl-tidy-lane](AGENTS.d/sycl-tidy-lane.md) | SYCL TUs reach clang-tidy only through generated compile database; `Tidy SYCL` is strict-required, always reports. |
| `tidy_changed_route.py`, `tests/test_tidy_changed_route.py` | [tidy-changed-route](AGENTS.d/tidy-changed-route.md) | Changed-files tidy jobs skip a file only for lane that measures it or live coverage exception; else fail naming it. |
| `tidy-drift-issue.sh`, `scheduled-failure-issue.sh`, `tests/test_tidy_drift_issue.py`, `tests/test_scheduled_failure_issue.py`, `tests/test_tidy_lanes_hosted_contract.py` | [tidy-hosted-lanes](AGENTS.d/tidy-hosted-lanes.md) | Every tidy lane is a required, path-routed check that says when it did not measure; nightly sweep keeps one drift issue. |
| `tidy-ratchet.py`, `tidy-baseline-*.json`, `tests/test_tidy_ratchet.py`, `tests/test_ci_impact.py`, `tests/test_tidy_scoped_write.py`, `tests/test_tidy_lane_container.py`, `tests/test_gen_gpu_compile_commands.py`, `gen-gpu-compile-commands.py`, `clang-tidy-hip.sh`, `/scripts/dev/tidy-lane.sh`, `/.clang-tidy`, `praetor_tidy_coverage.py`, `tests/test_praetor_tidy_coverage.py` | [tidy-ratchet](AGENTS.d/tidy-ratchet.md) | Baselines only via `make tidy-lane-write` (dev container); counts only decrease; `HeaderFilterRegex` starts `(^\|/)`. |
| `tidy_baseline.py`, `tidy-ratchet.py`, `tidy-baseline-*.json`, `check-tidy-coverage.py`, `tidy_changed_route.py`, `praetor_tidy_coverage.py`, `tests/test_tidy_ratchet.py`, `tests/test_tidy_scoped_write.py`, `tests/test_check_tidy_coverage.py`, `tests/test_tidy_changed_route.py`, `tests/test_praetor_tidy_coverage.py` | [tidy-tus-count](AGENTS.d/tidy-tus-count.md) | `tus` derives from `measured_sources`; every baseline reader rejects a missing or malformed source list. |
