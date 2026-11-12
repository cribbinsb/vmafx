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
/* Partial sums per scale (grid x of the first pass). */
#define MS_SSIM_REDUCE_BLOCKS 64
/* Threads per block of both passes; a power of two. */
#define MS_SSIM_REDUCE_THREADS 256
/* l, c and s. */
#define MS_SSIM_REDUCE_TERMS 3

/* Device addresses of one plane's term planes, by scale. */
typedef struct MsSsimReduceArgs {
    uint64_t l_terms[MS_SSIM_REDUCE_SCALES];
    uint64_t c_terms[MS_SSIM_REDUCE_SCALES];
    uint64_t s_terms[MS_SSIM_REDUCE_SCALES];
    uint64_t windows[MS_SSIM_REDUCE_SCALES];
} MsSsimReduceArgs;

#endif /* MS_SSIM_REDUCE_H_ */
