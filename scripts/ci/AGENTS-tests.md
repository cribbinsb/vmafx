<!-- GENERATED (`make docs-fragments-write`); do not hand-edit. -->
# Tests: `scripts/ci/` agent invariants

Parity + test infrastructure: cross-backend parity gate, exact twins, twin
drift, golden gate builds, Meson test env, test-suite registry, bench +
envtest helpers.

Parent index: [AGENTS.md](AGENTS.md).

Generated index. Match touched paths against `Touching`; read each matching
page first (none -> skip). Text above table binds every file. `Touching`
relative; leading `/` = repo root. New invariant -> `AGENTS.d/` page
([how](../../docs/development/agents-index.md)).

## Topic pages

| Touching | Read first | Invariant |
| --- | --- | --- |
| `check-dispatch-registry.sh`, `tests/test-check-dispatch-registry.sh`, `check-no-non-header-includes.sh`, `tests/test-check-no-non-header-includes.sh` | [core-source-gates](AGENTS.d/core-source-gates.md) | Every `vmaf_fex_*_<backend>` symbol is registered; `core/test/` translation units never include `.c` / `.cpp` sources. |
| `setup-envtest.sh`, `tests/test_envtest_single_source.py` | [envtest](AGENTS.d/envtest.md) | `setup-envtest.sh` consumes the `build-config.env` envtest fields; only `install` fetches; no `@latest`. |
| `tests/test_pr_body_gates.py`, `/core/test/test_stale_text_contract.py`, `/scripts/docs/tests/test_state_ledger_readers.py`, `tests/test_python_dependency_locks.py`, `/scripts/docs/tests/test_state_fragments.py`, `setup-golden-build.sh`, `golden-arm64-preflight.sh`, `tests/test_golden_gate_makefile_contract.py`, `/build-aux/aarch64-linux-gnu-clang.ini`, `/Makefile`, `tests/test-dedupe-gate.sh`, `tests/test_make_governance_engine_pin.py`, `tests/test_tidy_lane_container.py`, `tests/test_tidy_ratchet.py`, `tests/test_check_render_on_master.py`, `tests/test_deliverables_render_only.py` | [golden-gate-arm64](AGENTS.d/golden-gate-arm64.md) | Golden gate builds: one profile (`setup-golden-build.sh`), native and aarch64 cross; preflight before any configure. |
| `prefetch_go_modules.py`, `tests/test_prefetch_go_modules.py`, `tests/test_meson_suite_go_prefetch.py`, `tests/test_sanitizer_suite_timeouts.py`, `tests/test_meson_suite_checkout_history.py`, `tests/test_fetch_test_yuvs.py`, `/scripts/test/fetch-test-yuvs.sh`, `/scripts/codegen/proto_generate.py` | [meson-suite-downloads-and-timeouts](AGENTS.d/meson-suite-downloads-and-timeouts.md) | Suite jobs prefetch Go modules as suite user; sanitizer runs triple timeouts; fixtures share one retry policy. |
| `run_meson_test.py`, `/core/test/test_meson_secret_env_sanitization.py`, `/core/meson.build` | [meson-test-env](AGENTS.d/meson-test-env.md) | Every supported Meson test entry point goes through `run_meson_test.py`; it deletes governed credential keys first. |
| `exact_twins.d/*`, `cross_backend_calibration.py`, `/scripts/docs/generate-exact-twins.py`, `exact_twin_matrix.py` | [parity-exact-twins](AGENTS.d/parity-exact-twins.md) | Exact twin = fragment + ADR + matrix row; drifting twin fixed, never given tolerance. |
| `cross_backend_*.py`, `gpu_ulp_calibration.yaml`, `test_calibration.py`, `test_cross_backend_*.py`, `exact_twins.d/*` | [parity-gate](AGENTS.d/parity-gate.md) | `tolerance_for()` falls back to default; cell compares every metric; gate stays stdlib-only (macOS bundle). |
| `/api/run-result-timeline.schema.json`, `/api/testdata/run-result-timeline/*.json`, `run_result_timeline_contract.py`, `tests/test_run_result_timeline_schema.py` | [run-result-timeline-schema](AGENTS.d/run-result-timeline-schema.md) | Additive only: new member/event/enum needs a new schema_version; old versions keep all members; no remove/rename/retype. |
| `sycl-bench-env.sh`, `test-sycl-bench-env.sh` | [sycl-bench-env](AGENTS.d/sycl-bench-env.md) | `$ROOT` reaches `bash -c` only as positional argument of single-quoted body; test hook stays wired. |
| `/scripts/docs/tests/test_state_ledger_readers.py`, `tests/test_python_dependency_locks.py`, `tests/test_markdownlint_fragment_scope.py`, `/scripts/githooks/tests/test_commit_msg_stage.py`, `suite_registry.py`, `/.pre-commit-config.yaml`, `tests/test_suite_registry.py`, `/.github/test-suites.json`, `/requirements/locks/tooling-tests.in`, `tests/test_check_windows_c_syntax_new.py`, `test_git_fixture_isolation.py`, `tests/test_semgrep_new_session_leader_kill.py` | [test-suite-registry](AGENTS.d/test-suite-registry.md) | Every test file is in one suite with required checks; Tooling Tests runs registry, not hand list. |
| `twin-drift-*`, `tests/test-twin-drift-check.sh` | [twin-drift](AGENTS.d/twin-drift.md) | Job name sits verbatim in aggregator; parser rules change in script and test together; awk stays POSIX. |
| `upstream_parity.d/*`, `upstream_parity_allowlist.py`, `tests/test_upstream_parity_allowlist.py`, `/scripts/dev/upstream_parity.py`, `/scripts/dev/upstream_parity_matrix.py`, `/scripts/dev/upstream_parity_harness.c`, `/scripts/dev/tests/test_upstream_parity.py`, `/scripts/docs/generate-upstream-parity-allowlist.py`, `/testdata/bench_upstream_ab.py` | [upstream-parity](AGENTS.d/upstream-parity.md) | Inherited code = Netflix bits, measured in dev image only; difference = ADR + fragment; stale = remove. |
