/**
 *  Copyright 2026 Lusoris
 *  SPDX-License-Identifier: EUPL-1.2
 *
 *  ADR-0536: place for weak stubs of HIP HSACO blob symbols whose .hip
 *  kernel source does not build with `hipcc --genco` yet. No stub is
 *  defined today: ADR-0539 ported the last four kernels (adm_dwt2,
 *  adm_csf, adm_csf_den, adm_cm).
 *
 *  A weak stub keeps the host link working while a kernel is being ported.
 *  Once the kernel is registered in the `hip_kernel_sources` meson dict,
 *  its xxd-embedded `_hsaco` symbol is strong and overrides the stub, and
 *  the stub can be removed.
 */

#include <stddef.h>

/* `(name)[1]` declares the same array as `name[1]`: a declarator may be
 * parenthesised, and the macro argument then cannot bind to anything else. */
#define VMAF_HSACO_WEAK_STUB(name)                                                                 \
    __attribute__((weak)) const unsigned char(name)[1] = {0};                                      \
    __attribute__((weak)) const unsigned int name##_len = 0u;

/* The integer ADM HIP kernels now build standalone (ADR-0539); the four
 * `adm_*_hsaco` weak stubs that previously lived here have been removed.
 * Their strong symbols come from the xxd-embedded targets registered in
 * `core/src/meson.build::hip_kernel_sources`.
 *
 * No other HIP extractor currently requires a weak HSACO stub. The macro
 * above is retained as the recommended pattern for future port-in-progress
 * extractors so the host link stays green during incremental porting. */
