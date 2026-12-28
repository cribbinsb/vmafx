<!-- GENERATED (`make docs-fragments-write`); do not hand-edit. -->
<!-- markdownlint-disable MD013 -->
# AGENTS.md — dev/ (container infra)

Generated index. Match touched paths against `Touching`; read each matching
page first (none -> skip). Text above table binds every file. `Touching`
relative; leading `/` = repo root. New invariant -> `AGENTS.d/` page
([how](../docs/development/agents-index.md)).

Parent: [../AGENTS.md](../AGENTS.md).

Invariants for `dev/` tree agents must preserve across rebases and
follow-up PRs. See [Research-0135](../docs/research/0135-dev-mcp-container-stage-3-fix-2026-05-16.md)
for diagnosis establishing these.

## Containerfile invariants

## Topic pages

| Touching | Read first | Invariant |
| --- | --- | --- |
| `/scripts/docs/tests/test_state_ledger_readers.py`, `/scripts/ci/tests/test_ci_impact.py`, `/scripts/ci/tests/test_intel_oneapi_lock.py`, `Containerfile`, `/build-config.env`, `/docs/development/base-images.md`, `/scripts/ci/test_ffmpeg_series_pin.py`, `/scripts/ci/tests/test_check_old_org_refs.py`, `/scripts/ci/tests/test_prefetch_go_modules.py` | [base-images](AGENTS.d/base-images.md) | All base images default from build-config.env; no `COPY --from=<external image>`; declare named stages. |
| `Containerfile`, `/scripts/ci/tests/test_dev_image_build_stages.py`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [build-stages](AGENTS.d/build-stages.md) | libvmaf, FFmpeg build trees only in libvmaf-compile, ffmpeg-compile; image stages COPY their DESTDIR staging roots. |
| `Containerfile`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [cache-mounts](AGENTS.d/cache-mounts.md) | Apt cache mounts without cleanup; ccache mount with CCACHE_DIR; dockerfile:1.7 syntax; vmaf user uid/gid 2000. |
| `docker-compose.yml`, `scripts/dev-mcp-healthcheck.sh`, `scripts/test-dev-mcp-healthcheck.sh` | [compose-healthcheck](AGENTS.d/compose-healthcheck.md) | Healthcheck matches stdio transport via vmaf --version; 45s start period for CUDA; no socket check. |
| `docker-compose.yml`, `/scripts/ci/tests/test_dev_compose_corpus_mount.py` | [corpus-mount](AGENTS.d/corpus-mount.md) | dev-mcp and smoke-probe-cron each bind ${VMAFX_CORPUS_DIR:-./.corpus} read-only at /workspace/.corpus. |
| `scripts/dev-mcp-entrypoint.sh`, `Containerfile`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [entrypoint-unprivileged](AGENTS.d/entrypoint-unprivileged.md) | Entrypoint runs as `vmaf`; it changes path's mode or owner only if path is its own and change is needed. |
| `Containerfile`, `/ffmpeg-patches/series.txt`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [ffmpeg-encoders](AGENTS.d/ffmpeg-encoders.md) | Source-built SVT-AV1 and libvvenc; vendored AMF; QSV dual runtime; hardware encoder flags in FFmpeg configure. |
| `Containerfile`, `docker-compose.yml`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [gpu-backend-exposure](AGENTS.d/gpu-backend-exposure.md) | LD_LIBRARY_PATH includes tcm; no image ICD pins; /dev/dri directory bind-mounted; stage 3 backend probe. |
| `Containerfile`, `docker-compose.yml`, `scripts/dev-mcp-entrypoint.sh`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [gpu-plumbing](AGENTS.d/gpu-plumbing.md) | Entrypoint VK_DRIVER_FILES rewrite active; no HSA override; VA drivers in stage 1; NVIDIA graphics capability. |
| `/scripts/docs/tests/test_state_ledger_readers.py`, `/scripts/ci/tests/test_ci_impact.py`, `Containerfile`, `/scripts/ci/install-cuda-toolkit.sh`, `/scripts/ci/install-intel-oneapi.sh`, `scripts/intel_oneapi_lock.py`, `scripts/intel-oneapi.lock`, `/build-config.env`, `/scripts/ci/test_ffmpeg_series_pin.py`, `/scripts/ci/tests/test_check_old_org_refs.py`, `/scripts/ci/tests/test_prefetch_go_modules.py`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [package-names](AGENTS.d/package-names.md) | Use the CUDA installer, lock every oneAPI package and install rocm-hip-runtime-dev without rccl. |
| `/scripts/docs/tests/test_state_ledger_readers.py`, `/scripts/ci/tests/test_ci_impact.py`, `/scripts/ci/tests/test_intel_oneapi_lock.py`, `Containerfile`, `/build-config.env`, `/scripts/ci/test_ffmpeg_series_pin.py`, `/scripts/ci/tests/test_check_old_org_refs.py`, `/scripts/ci/tests/test_prefetch_go_modules.py` | [release-build](AGENTS.d/release-build.md) | Release bundle compiles in Debian 13 release-build; never base on Ubuntu; xxd and patchelf pinned. |
| `Containerfile`, `scripts/dev-mcp-entrypoint.sh`, `/ai/pyproject.toml`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [runtime-dependencies](AGENTS.d/runtime-dependencies.md) | LD_LIBRARY_PATH includes tbb; NEO/ROCm pinned to kernel UAPI; ORT_VERSION pinned and matches ai/pyproject.toml. |
| `Containerfile`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [shell-contract](AGENTS.d/shell-contract.md) | Declare SHELL with pipefail across build stages; array-based Go output count; explicit collection failure. |
| `scripts/smoke-probe-loop.sh`, `scripts/test-smoke-probe-loop.sh`, `scripts/dev-mcp-probe.sh`, `docker-compose.yml` | [smoke-probe-contract](AGENTS.d/smoke-probe-contract.md) | Exclusive backend selector, backend_used check; Go vmafx-mcp stdio; stable keys; failed sub-check exits 1; paired tests. |
| `Containerfile`, `/.dockerignore`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [source-tree-paths](AGENTS.d/source-tree-paths.md) | Library source path is core/, Python harness is compat/python-vmaf/; verify renames with targeted grep. |
| `/scripts/docs/tests/test_state_ledger_readers.py`, `/scripts/ci/tests/test_ci_impact.py`, `/scripts/ci/tests/test_intel_oneapi_lock.py`, `Containerfile`, `scripts/dev-mcp-entrypoint.sh`, `scripts/fetch-intel-neo.py`, `/build-config.env`, `/scripts/ci/test_ffmpeg_series_pin.py`, `/scripts/ci/tests/test_check_old_org_refs.py`, `/scripts/ci/tests/test_prefetch_go_modules.py` | [uapi-version-pins](AGENTS.d/uapi-version-pins.md) | NEO and ROCm match host kernel ABI; build-config.env owns pins; entrypoint probe runs argv without shell. |
| `Containerfile`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [user-ordering](AGENTS.d/user-ordering.md) | WORKDIR creates directories as root; precede non-root directory creations with explicit chown. |
| `Containerfile`, `/.github/actions/tidy-lane/action.yml`, `/scripts/ci/tests/test_intel_oneapi_lock.py` | [vulkan-loader](AGENTS.d/vulkan-loader.md) | Vulkan loader, headers, lavapipe in build-deps of the one dev image; build fails if vulkaninfo lacks llvmpipe. |
