/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 *  XPSNR feature extractor on the CPU: per-plane XPSNR of every frame
 *  (`xpsnr_y`, `xpsnr_cb`, `xpsnr_cr`, in dB). The reference for its CUDA
 *  twin (cuda/xpsnr_cuda.c): both reduce a frame to the same per-block
 *  integer sums and score them with xpsnr_score.h, so they agree exactly.
 *
 *  Option `fps` (required): the frame rate, which selects the temporal
 *  high-pass (first order up to 30 Hz, second order above; Sec. 3 of the
 *  paper cited in xpsnr_score.h). The sequence value is not pooled here:
 *  the paper's sequence XPSNR is the square-mean-root of eq. (10), which a
 *  caller derives from the per-frame values
 *  (20 log10(F / sum_i 10^(-XPSNR_i / 20))).
 */

#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "feature_collector.h"
#include "feature_extractor.h"
#include "log.h"
#include "opt.h"
#include "xpsnr_score.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit (ADR-1138). */

/* The previous frames the temporal high-pass reads: one back and two back. */
#define XPSNR_HISTORY 2u

typedef struct XpsnrState {
    double fps;
    bool second_order;
    XpsnrGeometry geometry;
    /* Luma of the frames one and two back, zero before the first frame. */
    uint8_t *history[XPSNR_HISTORY];
    uint64_t *sums;
    double *weights;
} XpsnrState;

static const VmafOption options[] = {
    {
        .name = "fps",
        .help = "frame rate in Hz: up to 30 selects the first-order temporal high-pass, "
                "above 30 the second-order one (required)",
        .offset = offsetof(XpsnrState, fps),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = 0.0,
        .min = 0.0,
        .max = 1000.0,
    },
    {0}};

static int close_xpsnr(VmafFeatureExtractor *fex)
{
    XpsnrState *s = fex->priv;
    for (unsigned i = 0; i < XPSNR_HISTORY; i++) {
        free(s->history[i]);
        s->history[i] = NULL;
    }
    free(s->sums);
    free(s->weights);
    s->sums = NULL;
    s->weights = NULL;
    return 0;
}

static int init_xpsnr(VmafFeatureExtractor *fex, enum VmafPixelFormat pix_fmt, unsigned bpc,
                      unsigned w, unsigned h)
{
    XpsnrState *s = fex->priv;
    const char *problem =
        xpsnr_input_problem(pix_fmt == VMAF_PIX_FMT_YUV420P && bpc == 8u, w, h, s->fps);
    if (problem) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "xpsnr: %ux%u: %s\n", w, h, problem);
        return -EINVAL;
    }
    s->second_order = s->fps > XPSNR_FIRST_ORDER_MAX_FPS;
    s->geometry = xpsnr_geometry(w, h);
    const unsigned blocks = xpsnr_block_count(&s->geometry);
    for (unsigned i = 0; i < XPSNR_HISTORY; i++)
        s->history[i] = calloc((size_t)w * h, 1);
    s->sums = calloc((size_t)blocks * XPSNR_SUMS_PER_BLOCK, sizeof(uint64_t));
    s->weights = calloc(blocks, sizeof(double));
    if (!s->history[0] || !s->history[1] || !s->sums || !s->weights) {
        close_xpsnr(fex);
        return -ENOMEM;
    }
    return 0;
}

static const uint8_t *plane_row(const VmafPicture *pic, unsigned plane, unsigned y)
{
    return (const uint8_t *)pic->data[plane] + (size_t)y * pic->stride[plane];
}

/* |h_s| + gamma |h_t| at an interior luma sample (eqs. (8), (13), (15)). */
static unsigned sample_activity(const VmafPicture *ref, unsigned x, unsigned y, unsigned width,
                                const uint8_t *prev1, const uint8_t *prev2, bool second_order)
{
    const uint8_t *above = plane_row(ref, 0, y - 1u);
    const uint8_t *row = plane_row(ref, 0, y);
    const uint8_t *below = plane_row(ref, 0, y + 1u);
    const int cur = row[x];
    const int spatial = 12 * cur - 2 * (above[x] + below[x] + row[x - 1u] + row[x + 1u]) -
                        (above[x - 1u] + above[x + 1u] + below[x - 1u] + below[x + 1u]);
    const size_t at = (size_t)y * width + x;
    const int temporal = second_order ? cur - 2 * prev1[at] + prev2[at] : cur - prev1[at];
    return (unsigned)abs(spatial) + XPSNR_TEMPORAL_WEIGHT * (unsigned)abs(temporal);
}

/* The sums of luma block (bx, by) of one frame. */
static void block_sums(const XpsnrState *s, const VmafPicture *ref, const VmafPicture *dist,
                       unsigned bx, unsigned by, uint64_t *sums)
{
    const XpsnrGeometry *g = &s->geometry;
    for (unsigned p = 0; p < XPSNR_PLANES; p++) {
        const unsigned n = p ? g->block / 2u : g->block;
        const unsigned x1 = (bx + 1u) * n < g->plane_width[p] ? (bx + 1u) * n : g->plane_width[p];
        const unsigned y1 = (by + 1u) * n < g->plane_height[p] ? (by + 1u) * n : g->plane_height[p];
        uint64_t sse = 0;
        for (unsigned y = by * n; y < y1; y++) {
            const uint8_t *r = plane_row(ref, p, y);
            const uint8_t *d = plane_row(dist, p, y);
            for (unsigned x = bx * n; x < x1; x++) {
                const int diff = (int)r[x] - (int)d[x];
                sse += (uint64_t)(diff * diff);
            }
        }
        sums[XPSNR_SUM_SSE_Y + p] = sse;
    }
    /* The picture's outermost samples are not filtered. */
    const unsigned n = g->block;
    const unsigned x0 = bx * n > 1u ? bx * n : 1u;
    const unsigned y0 = by * n > 1u ? by * n : 1u;
    const unsigned x1 = (bx + 1u) * n < g->width - 1u ? (bx + 1u) * n : g->width - 1u;
    const unsigned y1 = (by + 1u) * n < g->height - 1u ? (by + 1u) * n : g->height - 1u;
    uint64_t activity = 0;
    uint64_t filtered = 0;
    for (unsigned y = y0; y < y1; y++) {
        for (unsigned x = x0; x < x1; x++)
            activity += sample_activity(ref, x, y, g->width, s->history[0], s->history[1],
                                        s->second_order);
        filtered += x1 > x0 ? x1 - x0 : 0u;
    }
    sums[XPSNR_SUM_ACTIVITY] = activity;
    sums[XPSNR_SUM_FILTERED] = filtered;
}

/* history[0] <- this frame's luma, history[1] <- the previous one. */
static void push_history(XpsnrState *s, const VmafPicture *ref)
{
    uint8_t *oldest = s->history[1];
    s->history[1] = s->history[0];
    s->history[0] = oldest;
    for (unsigned y = 0; y < s->geometry.height; y++)
        memcpy(oldest + (size_t)y * s->geometry.width, plane_row(ref, 0, y), s->geometry.width);
}

static const char *const feature_names[XPSNR_PLANES] = {"xpsnr_y", "xpsnr_cb", "xpsnr_cr"};

static int extract_xpsnr(VmafFeatureExtractor *fex, VmafPicture *ref_pic, VmafPicture *ref_pic_90,
                         VmafPicture *dist_pic, VmafPicture *dist_pic_90, unsigned index,
                         VmafFeatureCollector *feature_collector)
{
    (void)ref_pic_90;
    (void)dist_pic_90;
    XpsnrState *s = fex->priv;
    const XpsnrGeometry *g = &s->geometry;
    for (unsigned by = 0; by < g->blocks_y; by++)
        for (unsigned bx = 0; bx < g->blocks_x; bx++)
            block_sums(s, ref_pic, dist_pic, bx, by,
                       s->sums + ((size_t)by * g->blocks_x + bx) * XPSNR_SUMS_PER_BLOCK);
    push_history(s, ref_pic);

    double scores[XPSNR_PLANES];
    xpsnr_frame_scores(g, s->sums, s->weights, scores);
    for (unsigned p = 0; p < XPSNR_PLANES; p++) {
        const int err =
            vmaf_feature_collector_append(feature_collector, feature_names[p], scores[p], index);
        if (err)
            return err;
    }
    return 0;
}

static const char *provided_features[] = {"xpsnr_y", "xpsnr_cb", "xpsnr_cr", NULL};

// NOLINTNEXTLINE(misc-use-internal-linkage): registered in feature_extractor.cpp's list.
VmafFeatureExtractor vmaf_fex_xpsnr = {
    .name = "xpsnr",
    .init = init_xpsnr,
    .extract = extract_xpsnr,
    .close = close_xpsnr,
    .options = options,
    .priv_size = sizeof(XpsnrState),
    .provided_features = provided_features,
    /* Every frame, in order: the temporal high-pass reads the frames before. */
    .flags = VMAF_FEATURE_EXTRACTOR_TEMPORAL,
};

/* NOLINTEND(modernize-use-nullptr) */
