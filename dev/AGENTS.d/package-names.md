---
paths:
  - scripts/docs/tests/test_state_ledger_readers.py
  - scripts/ci/tests/test_ci_impact.py
  - dev/Containerfile
  - scripts/ci/install-cuda-toolkit.sh
  - scripts/ci/install-intel-oneapi.sh
  - dev/scripts/intel_oneapi_lock.py
  - dev/scripts/intel-oneapi.lock
  - build-config.env
  - scripts/ci/test_ffmpeg_series_pin.py
  - scripts/ci/tests/test_check_old_org_refs.py
  - scripts/ci/tests/test_prefetch_go_modules.py
  - scripts/ci/tests/test_intel_oneapi_lock.py
invariant: Use the CUDA installer, lock every oneAPI package and install rocm-hip-runtime-dev without rccl.
---
<!-- markdownlint-disable MD013 -->
# GPU SDK package names in Containerfile

## CUDA package names

- Use `scripts/ci/install-cuda-toolkit.sh --mode=full`; do not recreate apt
  bootstrap or install bare `cuda-toolkit-<series>` here. `build-config.env`
  owns `CUDA_APT_PACKAGE`, `CUDA_APT_LOCK_RELEASE`, and exact toolkit,
  nvcc, and cudart Debian versions (ADR-1285 / ADR-1306). installer passes
  `package=version` and verifies installed dpkg values.
- Do NOT install `libcuda1` (runtime driver) — must come from
  `nvidia-container-runtime` at run-time; baking it in shadows host
  driver.
- Do NOT install `cuda-compiler` — legacy alias no longer existing in
  NVIDIA CUDA channels; full mode installs exact toolkit and nvcc packages.

## Intel oneAPI packages

- Use `scripts/ci/install-intel-oneapi.sh --mode=repo` for the pinned signer.
  The dev image takes every `name=version` from `dev/scripts/intel-oneapi.lock`.
  Pinning `intel-basekit` alone lets apt upgrade its dependencies.
- Keep the exact preferences before the wildcard refusals. Verify the full
  installed set with `intel_oneapi_lock.py --verify`. Refresh the lock and
  dependency fixture together following `docs/development/dev-mcp.md`.
  GPU drivers and the release compiler keep their own pins.

## ROCm / HIP package names

- Use `rocm-hip-runtime-dev` (not `rocm-hip-sdk`).
- `rocm-hip-sdk` transitively installs `rccl` (multi-GPU
  collectives), depends on `libdrm-amdgpu-amdgpu1` +
  `libdrm2-amdgpu` — packages absent from ROCm noble apt repo.
  libvmaf HIP kernels use one GPU per worker; rccl not needed.
