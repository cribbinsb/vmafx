/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 *  XPSNR, the extended perceptually weighted PSNR: the per-frame scoring
 *  shared by the CPU extractor (xpsnr.c) and its CUDA twin
 *  (cuda/xpsnr_cuda.c). Both reduce a frame to per-block integer sums
 *  (XpsnrSum); everything after that is here, in one place, so the two
 *  backends score identical sums identically.
 *
 *  Definition: C. R. Helmrich, S. Bosse, H. Schwarz, D. Marpe, T. Wiegand,
 *  "A study of the extended perceptually weighted peak signal-to-noise ratio
 *  (XPSNR) for video compression with different resolutions and bit depths",
 *  ITU Journal: ICT Discoveries 3(1), 2020 (equations cited below as "eq.").
 *  The paper leaves a few details open; these follow the behaviour of
 *  FFmpeg's xpsnr filter, measured as a black box on synthetic pictures
 *  (none of its code is used): the block size is a multiple of 4, the
 *  picture's outermost samples are not filtered and a block's activity is
 *  averaged over its filtered samples only, frames before the first count
 *  as black, the activity floor is 1 (eq. (8)'s a_min at the 4x scale of
 *  H_s) and each block weight is rounded to 0.01. Per-frame values agree
 *  with that filter to within 0.005 dB.
 *
 *  Scope: 8-bit 4:2:0 up to 2048x1280 luma samples. Larger pictures need
 *  the paper's downsampled high-pass (Sec. 6, eq. (14)), not implemented:
 *  init refuses them.
 */
#ifndef FEATURE_XPSNR_SCORE_H_
#define FEATURE_XPSNR_SCORE_H_

#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Per block, in this order: the sum of |h_s| + gamma |h_t| over the block's
 * filtered samples, their count, and the squared error of each plane. */
enum XpsnrSum {
    XPSNR_SUM_ACTIVITY = 0,
    XPSNR_SUM_FILTERED,
    XPSNR_SUM_SSE_Y,
    XPSNR_SUM_SSE_CB,
    XPSNR_SUM_SSE_CR,
    XPSNR_SUMS_PER_BLOCK,
};

#define XPSNR_PLANES 3u
/* gamma, the temporal high-pass weight (Sec. 3). */
#define XPSNR_TEMPORAL_WEIGHT 2u
/* Frame rates up to this use the first-order temporal high-pass, faster ones
 * the second-order one (Sec. 3). */
#define XPSNR_FIRST_ORDER_MAX_FPS 30.0
/* Largest picture without the downsampled high-pass (Sec. 6). */
#define XPSNR_MAX_PLAIN_AREA (2048u * 1280u)
/* Pictures up to this size smooth their block weights (Sec. 6, eq. (16)). */
#define XPSNR_SMOOTHING_MAX_AREA (640u * 480u)
/* The reference picture size of eqs. (6) and (12). */
#define XPSNR_UHD_AREA (3840.0 * 2160.0)
/* Smallest block (eq. (6) rounds to a multiple of 4). */
#define XPSNR_MIN_BLOCK 4u
/* Activity floor, in units of the block mean of |h_s| / 4. */
#define XPSNR_MIN_ACTIVITY 1.0
/* Block weights are kept to this many steps per unit. */
#define XPSNR_WEIGHT_STEPS 100.0
/* The value of a frame without (weighted) error; also the ceiling of any
 * frame (nceval's PSNR cap). */
#define XPSNR_MAX_DB 100.0
#define XPSNR_PEAK_8BIT 255.0

typedef struct XpsnrGeometry {
    unsigned width, height; /* luma */
    unsigned plane_width[XPSNR_PLANES], plane_height[XPSNR_PLANES];
    unsigned block; /* N, luma samples; chroma blocks are N / 2 */
    unsigned blocks_x, blocks_y;
    double sqrt_a_pic; /* sqrt of eq. (12)'s a_pic at 8 bits */
    bool smooth;       /* eq. (16) applies */
} XpsnrGeometry;

/* Why an input cannot be scored, or NULL. `is_420_8bit`: the picture format. */
static inline const char *xpsnr_input_problem(bool is_420_8bit, unsigned width, unsigned height,
                                              double fps)
{
    if (!is_420_8bit)
        return "only 8-bit 4:2:0 pictures are supported";
    if ((uint64_t)width * height > XPSNR_MAX_PLAIN_AREA || width < 3u || height < 3u)
        return "pictures must be 3x3 to 2048x1280 luma samples (larger ones need the "
               "downsampled high-pass, not implemented)";
    if (!(fps > 0.0))
        return "the frame rate (option fps) is required";
    return NULL;
}

/* N of eq. (6), as a multiple of 4. */
static inline unsigned xpsnr_block_size(unsigned width, unsigned height)
{
    const double quarter = 32.0 * sqrt((double)width * (double)height / XPSNR_UHD_AREA);
    const unsigned block = 4u * (unsigned)floor(quarter + 0.5);
    return block < XPSNR_MIN_BLOCK ? XPSNR_MIN_BLOCK : block;
}

/* The geometry of an 8-bit 4:2:0 picture of `width` x `height` luma samples. */
static inline XpsnrGeometry xpsnr_geometry(unsigned width, unsigned height)
{
    XpsnrGeometry g;
    g.width = width;
    g.height = height;
    g.plane_width[0] = width;
    g.plane_height[0] = height;
    for (unsigned p = 1; p < XPSNR_PLANES; p++) {
        g.plane_width[p] = (width + 1u) / 2u;
        g.plane_height[p] = (height + 1u) / 2u;
    }
    g.block = xpsnr_block_size(width, height);
    g.blocks_x = (width + g.block - 1u) / g.block;
    g.blocks_y = (height + g.block - 1u) / g.block;
    /* eq. (12) at BD = 8, beta = 1/2: a_pic = 2^(16 - 9) sqrt(3840 * 2160 / (W H)). */
    g.sqrt_a_pic = sqrt(128.0 * sqrt(XPSNR_UHD_AREA / ((double)width * (double)height)));
    g.smooth = (uint64_t)width * height <= XPSNR_SMOOTHING_MAX_AREA;
    return g;
}

static inline unsigned xpsnr_block_count(const XpsnrGeometry *g)
{
    return g->blocks_x * g->blocks_y;
}

/* eq. (9): w_k = sqrt(a_pic / a_k) with a_k the squared block mean of eq. (8),
 * rounded to 0.01; then eq. (16)'s in-place smoothing in raster order. */
static inline void xpsnr_block_weights(const XpsnrGeometry *g, const uint64_t *sums,
                                       double *weights)
{
    const unsigned blocks = xpsnr_block_count(g);
    for (unsigned k = 0; k < blocks; k++) {
        const uint64_t *s = sums + (size_t)k * XPSNR_SUMS_PER_BLOCK;
        const uint64_t filtered = s[XPSNR_SUM_FILTERED];
        const double mean =
            filtered ? (double)s[XPSNR_SUM_ACTIVITY] / (4.0 * (double)filtered) : 0.0;
        const double weight = g->sqrt_a_pic / fmax(XPSNR_MIN_ACTIVITY, mean);
        weights[k] = floor(weight * XPSNR_WEIGHT_STEPS + 0.5) / XPSNR_WEIGHT_STEPS;
    }
    if (!g->smooth)
        return;
    /* The left and top neighbours are already smoothed, the right one not yet. */
    for (unsigned k = 1; k < blocks; k++) {
        const unsigned x = k % g->blocks_x;
        const double left = x > 0u ? weights[k - 1u] : 0.0;
        const double top = k >= g->blocks_x ? weights[k - g->blocks_x] : 0.0;
        const double right = x + 1u < g->blocks_x ? weights[k + 1u] : 0.0;
        weights[k] = fmin(weights[k], fmax(left, fmax(top, right)));
    }
}

/* eq. (3) per plane, with the weighted block SSE of eq. (4), in dB, capped at
 * XPSNR_MAX_DB. `weights` is scratch of xpsnr_block_count() doubles. */
static inline void xpsnr_frame_scores(const XpsnrGeometry *g, const uint64_t *sums,
                                      double *weights, double scores[XPSNR_PLANES])
{
    xpsnr_block_weights(g, sums, weights);
    const unsigned blocks = xpsnr_block_count(g);
    for (unsigned p = 0; p < XPSNR_PLANES; p++) {
        double weighted = 0.0;
        for (unsigned k = 0; k < blocks; k++)
            weighted +=
                weights[k] * (double)sums[(size_t)k * XPSNR_SUMS_PER_BLOCK + XPSNR_SUM_SSE_Y + p];
        const double area = (double)g->plane_width[p] * (double)g->plane_height[p];
        const double db =
            weighted > 0.0
                ? 10.0 * log10(area * XPSNR_PEAK_8BIT * XPSNR_PEAK_8BIT / weighted)
                : XPSNR_MAX_DB;
        scores[p] = fmin(db, XPSNR_MAX_DB);
    }
}

#endif /* FEATURE_XPSNR_SCORE_H_ */
