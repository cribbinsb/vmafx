# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

# Included from core/src/meson.build via `subdir('hip')`. Paths
# below are relative to core/src/hip/. The feature extractors live
# under core/src/feature/hip/, so we use a `..` walk to reach them.
#
# The HIP runtime is required: configuration fails when neither the
# `hip-lang` dependency nor `amdhip64` with `hip/hip_runtime_api.h`
# is found (see the runtime linkage block below).
#
# `kernel_template.c` carries the per-frame async lifecycle helpers
# (stream + event pair + readback alloc/free) that mirror
# `cuda/kernel_template.h`. Not every extractor below calls them:
# integer_adm_hip.c, integer_vif_hip.c and ssimulacra2_hip.c, for
# example, manage their own streams and buffers.
#
# The device kernels are built only with `enable_hipcc=true`. Without
# it the extractors still compile and register, but every path that
# needs a kernel returns -ENOSYS: some extractors report it from
# `init()`, others only from `submit()`. A successful `init()` does not
# prove that the device kernels are present.
hip_sources += files(
    'common.c',
    'picture_hip.c',
    # ADR-1408: the frame planes a state uploads once and every twin reads.
    'shared_frame.c',
    # dispatch_strategy.c (vmaf_hip_dispatch_supports, VMAF_HIP_DISPATCH) was
    # deleted by ADR-1571: no production caller; --backend hip routes through
    # the VMAF_FEATURE_EXTRACTOR_HIP flag.
    'kernel_template.c',
    # adm_hip.c, vif_hip.c, motion_hip.c were deleted by ADR-0546:
    # they defined only vmaf_hip_{adm,vif,motion}_{init,run,destroy} stubs
    # (init=0, run=-ENOSYS) with no VmafFeatureExtractor registration and
    # zero callers anywhere in the repo. feature_hip.h (their only header)
    # was also removed. See ADR-0546 for the full audit trail.
    '../feature/hip/integer_psnr_hip.c',
    '../feature/hip/ciede_hip.c',
    '../feature/hip/float_moment_hip.c',
    '../feature/hip/integer_motion_v2_hip.c',
    # ADR-1377: the diff-first motion SAD launcher both motion twins call.
    '../feature/hip/integer_motion_sad_hip.c',
    # integer_motion_hip: HIP port of the integer motion extractor (ADR-0528).
    # Mirrors `feature/cuda/integer_motion_cuda.c` — TEMPORAL flag, per-frame
    # SAD reduction, motion3 5-frame window. Emits motion_score, motion2_score,
    # motion3_score. Registered under `#if HAVE_HIP` in feature_extractor.c.
    '../feature/hip/integer_motion_hip.c',
    '../feature/hip/float_motion_hip.c',
    '../feature/hip/float_ssim_hip.c',
    # T7-10b first real kernel: float_psnr_hip (ADR-0254). Registered under
    # `#if HAVE_HIP` in feature_extractor.c. With `enable_hipcc=true` the
    # HSACO blob is embedded and the kernel runs on device; without it
    # init() fails.
    '../feature/hip/float_psnr_hip.c',
    # integer_vif_hip: real HIP port of the integer VIF extractor.
    # Eight kernels in integer_vif/vif_statistics.hip (four vertical +
    # four horizontal, one per scale); compiled to HSACO when
    # enable_hipcc=true. Without it init() fails.
    '../feature/hip/integer_vif_hip.c',
    # T7-10b batch-2 twelfth consumer: float_adm_hip (ADR-0468). Mirrors the
    # CUDA twin `feature/cuda/float_adm_cuda.c` — 4-stage DWT+CSF+CM
    # pipeline, 16 launches per frame, host double-precision reduction.
    # With `enable_hipcc=true` the HSACO blob runs on device; without it
    # submit() returns -ENOSYS.
    '../feature/hip/float_adm_hip.c',
    # integer_cambi_hip: HIP port of CAMBI extractor.
    # Registered as #if HAVE_HIP entry in feature_extractor.c.
    '../feature/hip/integer_cambi_hip.c',
    # ADR-0533: full HIP-extractor registration sweep. Each TU below
    # already declares `VmafFeatureExtractor vmaf_fex_*_hip` and mirrors
    # a CUDA twin call-graph-for-call-graph, but was never compiled into
    # the HIP runtime archive. The companion edit in
    # `core/src/feature/feature_extractor.cpp` adds the extern + registry
    # entry for each so `vmaf_get_feature_extractor_by_name` resolves.
    #
    # Without `enable_hipcc=true` init() fails, except in
    # float_vif_hip.c and integer_psnr_hvs_hip.c: their init() can succeed
    # and submit() returns -ENOSYS. With it the HSACO blobs run on device.
    '../feature/hip/float_vif_hip.c',
    '../feature/hip/integer_adm_hip.c',
    '../feature/hip/integer_ms_ssim_hip.c',
    '../feature/hip/integer_psnr_hvs_hip.c',
    '../feature/hip/integer_ssim_hip.c',
    '../feature/hip/ssimulacra2_hip.c',
    # ADR-0964 / ADR-1384: speed_chroma_hip + speed_temporal_hip — HIP GPU
    # twins, device-resident since ADR-1384: both run the one SpEED chain of
    # speed_hip_pipeline.c (kernels: feature/hip/speed/speed_pipeline.hip),
    # with no host stage and one wait per frame. Without enable_hipcc=true
    # init() fails.
    '../feature/hip/speed_chroma_hip.c',
    '../feature/hip/speed_temporal_hip.c',
    '../feature/hip/speed_hip_pipeline.c',
    # ADR-0537: place for weak fallback definitions of HSACO blob symbols
    # whose .hip kernel source does not build with `hipcc --genco` yet. It
    # defines none today: all kernels, the four integer_adm ones included
    # (ADR-0539), are in `hip_kernel_sources` in src/meson.build.
    '../feature/hip/hip_hsaco_stubs.c',
    # Note: speed_chroma_hip.c and speed_temporal_hip.c are already included
    # above (ADR-0964 / ADR-1384 block). The ADR-0852 duplicate wiring
    # has been removed to prevent duplicate-symbol link errors.
)

# T7-10b runtime linkage. ROCm ships `hip_runtime_api.h` under
# `/opt/rocm/include` and the host runtime under
# `/opt/rocm/lib/libamdhip64.so`. The ROCm 7.x package does NOT
# publish a `hip-lang.pc`; the cmake config is the supported
# discovery path. Try meson's pkg-config / cmake probe first; on
# miss, fall back to a manual `find_library` rooted at the usual
# ROCm install prefixes plus an `HIP_PATH` env override.
hip_search_paths = []
hip_path_env = run_command(
    'sh', '-c', 'printf %s "${HIP_PATH:-}"', check: true).stdout()
if hip_path_env != ''
    hip_search_paths += [hip_path_env / 'lib', hip_path_env / 'lib64']
endif
hip_search_paths += [
    '/opt/rocm/lib',
    '/opt/rocm/lib64',
    '/usr/lib/x86_64-linux-gnu',
    '/usr/lib64',
]

hip_runtime_dep = dependency('hip-lang', required: false)
if not hip_runtime_dep.found()
    hip_lib = cc.find_library('amdhip64',
        dirs: hip_search_paths,
        required: true)
    hip_include_candidates = []
    if hip_path_env != ''
        hip_include_candidates += hip_path_env / 'include'
    endif
    hip_include_candidates += ['/opt/rocm/include', '/usr/include']
    hip_include_dir = ''
    foreach candidate : hip_include_candidates
        if hip_include_dir == '' and run_command(
            'sh', '-c', 'test -f "@0@/hip/hip_runtime_api.h"'.format(candidate),
            check: false).returncode() == 0
            hip_include_dir = candidate
        endif
    endforeach
    if hip_include_dir == ''
        error('HIP runtime header `<hip/hip_runtime_api.h>` not found. ' +
              'Set HIP_PATH or install rocm-hip-runtime-dev.')
    endif
    hip_runtime_dep = declare_dependency(
        dependencies: [hip_lib],
        include_directories: include_directories(hip_include_dir, is_system: true),
    )
endif

# `<hip/hip_runtime_api.h>` refuses to compile unless one of the platform
# macros is set, so every HIP host TU needs it. It used to arrive two ways:
# `-D__HIP_PLATFORM_AMD__=1` on the fallback branch above, and a hand-written
# `#define __HIP_PLATFORM_AMD__ 1` at the top of eight host sources. The macro is
# in the reserved `__`-prefixed namespace, so each of those files tripped
# cert-dcl37-c the moment a PR touched it (bug ledger L-36), and the define
# never covered the `dependency('hip-lang')` branch at all -- a pkg-config
# ROCm would have relied entirely on the in-file copies.
#
# Declaring it here covers BOTH branches from one place, which is what let the
# in-file defines go. Keep it outside the `if`: moving it back inside
# re-creates the gap.
hip_deps += declare_dependency(compile_args: ['-D__HIP_PLATFORM_AMD__=1'])
hip_deps += hip_runtime_dep
