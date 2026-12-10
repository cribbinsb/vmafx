/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 * Shared host/device layout of the on-device MS-SSIM term reduction
 * (ms_ssim_reduce_terms / ms_ssim_reduce_partials in ms_ssim_score.cu).
 *
 * Every scale's l, c and s terms are summed on the device in a fixed order:
 * block b of scale i always adds the same contiguous range of windows, each
 * thread a fixed stride of it, and the block and partial sums use one fixed
 * tree. The result is therefore the same on every run, for every stream
 * count and batch size; it differs from the host's raster-order sum only by
 * double rounding (~1e-16 relative per scale sum), and only the float
 * rounding of a per-scale mean can expose that (~1e-8 on the score).
 */
#ifndef MS_SSIM_REDUCE_H_
#define MS_SSIM_REDUCE_H_

#include <stdint.h>

#define MS_SSIM_REDUCE_SCALES 5
/* Threads per block of both passes; a power of two. */
#define MS_SSIM_REDUCE_THREADS 256
/* l, c and s. */
#define MS_SSIM_REDUCE_TERMS 3

/* Where each scale's block partials sit in the partials buffer: scale i's
 * term t starts at base[i] + t * blocks[i] (ms_ssim_vert_lcs_sum). */
typedef struct MsSsimPartialsLayout {
    uint32_t base[MS_SSIM_REDUCE_SCALES];
    uint32_t blocks[MS_SSIM_REDUCE_SCALES];
} MsSsimPartialsLayout;

#endif /* MS_SSIM_REDUCE_H_ */
