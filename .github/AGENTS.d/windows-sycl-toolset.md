---
paths:
  - scripts/docs/tests/test_state_ledger_readers.py
  - scripts/ci/tests/test_ci_impact.py
  - .github/workflows/libvmaf-build-matrix.yml
  - .github/workflows/windows-tester-bundle.yml
  - build-config.env
  - scripts/ci/test_windows_sycl_toolset_contract.py
  - scripts/ci/test_ffmpeg_series_pin.py
  - scripts/ci/tests/test_check_old_org_refs.py
  - scripts/ci/tests/test_prefetch_go_modules.py
  - core/test/test_meson_secret_env_sanitization.py
invariant: Shared Windows SYCL pin in build-config.env. Verify installer size and SHA-256. Probe AOT before configure.
---
# Windows SYCL toolset (ADR-3568)

One Windows oneAPI pin in `build-config.env` for Builds and the tester zip.
Verify installer size and SHA-256 before extraction. Skip VS2026 integration.
Keep refused AOT set `tgllp,adl-s,adl-p,adl-n,rpl-s,rpl-p`. Probe before
configure. Pass accepted targets to Meson. SYCL zip overlay carries the AOT
parser for older source refs. Both selectors watch the shared pin and loader. Contract:
`scripts/ci/test_windows_sycl_toolset_contract.py`.
After pruning, require every run-time DLL name as a whole name in another shipped
Intel DLL.
