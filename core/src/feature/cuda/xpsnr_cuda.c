/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 *  XPSNR feature extractor on the CUDA backend: the twin of the CPU
 *  reference (../xpsnr.c), with the same features, option and limits.
 *
 *  Per frame, one kernel launch (xpsnr/xpsnr_score.cu) reduces each XPSNR
 *  block to its integer sums and keeps the luma for the next frames'
 *  temporal high-pass; one device-to-host copy brings the sums back
 *  (5 x 8 bytes per block, ~20 KB at 720p), and the host scores them with
 *  xpsnr_score.h exactly as the CPU extractor does. The block weights and
 *  their smoothing (eq. (16), a raster-order recurrence) are a few hundred
 *  operations per frame, so they stay on the host.
 *
 *  Ordering: each frame's kernel waits for the previous frame's (its
 *  `lc.submit` event), because it reads the history slots that one wrote.
 */

#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

#include "common.h"
#include "feature_collector.h"
#include "feature_extractor.h"
#include "log.h"
#include "opt.h"
#include "picture.h"
#include "picture_cuda.h"
#include "cuda/xpsnr_cuda.h"
#include "cuda/cuda_helper.cuh"
#include "cuda/kernel_template.h"
#include "xpsnr_score.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit (ADR-1138). */

typedef struct XpsnrStateCuda {
    VmafCudaKernelLifecycle lc;
    VmafCudaKernelReadback rb; /* the per-block sums */
    VmafCudaBuffer *history;   /* XPSNR_CUDA_HISTORY_SLOTS luma planes */
    CUmodule module;
    CUfunction func;
    double fps;
    bool second_order;
    XpsnrGeometry geometry;
    double *weights;
    unsigned index;
} XpsnrStateCuda;

/* The CPU extractor's table (xpsnr.c): same name, default and range. */
static const VmafOption options[] = {
    {
        .name = "fps",
        .help = "frame rate in Hz: up to 30 selects the first-order temporal high-pass, "
                "above 30 the second-order one (required)",
        .offset = offsetof(XpsnrStateCuda, fps),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = 0.0,
        .min = 0.0,
        .max = 1000.0,
    },
    {0}};

static int xpsnr_cuda_unwind(VmafFeatureExtractor *fex, XpsnrStateCuda *s, int cause)
{
    int rc = cause;
    const int phase_rc = vmaf_cuda_kernel_lifecycle_close(&s->lc, fex->cu_state);
    if (phase_rc)
        return rc ? rc : phase_rc;
    int e = vmaf_cuda_kernel_readback_free(&s->rb, fex->cu_state);
    if (e && !rc)
        rc = e;
    e = vmaf_cuda_buffer_free_owned(fex->cu_state, &s->history);
    if (e && !rc)
        rc = e;
    e = vmaf_cuda_module_unload(fex->cu_state, &s->module);
    if (e && !rc)
        rc = e;
    free(s->weights);
    s->weights = NULL;
    return rc;
}

static int init_fex_cuda(VmafFeatureExtractor *fex, enum VmafPixelFormat pix_fmt, unsigned bpc,
                         unsigned w, unsigned h)
{
    XpsnrStateCuda *s = fex->priv;
    CudaFunctions *cu_f = fex->cu_state->f;
    const char *problem =
        xpsnr_input_problem(pix_fmt == VMAF_PIX_FMT_YUV420P && bpc == 8u, w, h, s->fps);
    if (problem) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "xpsnr_cuda: %ux%u: %s\n", w, h, problem);
        return -EINVAL;
    }
    s->second_order = s->fps > XPSNR_FIRST_ORDER_MAX_FPS;
    s->geometry = xpsnr_geometry(w, h);
    const unsigned blocks = xpsnr_block_count(&s->geometry);

    int err = vmaf_cuda_kernel_lifecycle_init(&s->lc, fex->cu_state);
    if (err)
        return xpsnr_cuda_unwind(fex, s, err);

    int _cuda_err = 0;
    int ctx_pushed = 0;
    CHECK_CUDA_GOTO(cu_f, cuCtxPushCurrent(fex->cu_state->ctx), fail);
    ctx_pushed = 1;
    CHECK_CUDA_GOTO(cu_f, cuModuleLoadData(&s->module, xpsnr_score_ptx), fail);
    CHECK_CUDA_GOTO(cu_f, cuModuleGetFunction(&s->func, s->module, "xpsnr_block_sums_8bpc"), fail);
    CHECK_CUDA_GOTO(cu_f, cuCtxPopCurrent(NULL), fail);

    err = vmaf_cuda_kernel_readback_alloc(&s->rb, fex->cu_state,
                                          (size_t)blocks * XPSNR_SUMS_PER_BLOCK * sizeof(uint64_t));
    if (!err)
        err = vmaf_cuda_buffer_alloc(fex->cu_state, &s->history,
                                     (size_t)XPSNR_CUDA_HISTORY_SLOTS * w * h);
    if (err)
        return xpsnr_cuda_unwind(fex, s, err);
    s->weights = calloc(blocks, sizeof(double));
    if (!s->weights)
        return xpsnr_cuda_unwind(fex, s, -ENOMEM);
    return 0;

fail:
    if (ctx_pushed)
        (void)cu_f->cuCtxPopCurrent(NULL);
    return xpsnr_cuda_unwind(fex, s, _cuda_err);
}

static int submit_fex_cuda(VmafFeatureExtractor *fex, VmafPicture *ref_pic, VmafPicture *ref_pic_90,
                           VmafPicture *dist_pic, VmafPicture *dist_pic_90, unsigned index)
{
    (void)ref_pic_90;
    (void)dist_pic_90;
    XpsnrStateCuda *s = fex->priv;
    CudaFunctions *cu_f = fex->cu_state->f;
    s->index = index;

    CUstream pic_stream = vmaf_cuda_picture_get_stream(ref_pic);
    int err = vmaf_cuda_kernel_submit_pre_launch(&s->lc, fex->cu_state, &s->rb, pic_stream,
                                                 vmaf_cuda_picture_get_ready_event(dist_pic));
    if (err)
        return err;
    if (index == 0u) {
        /* Frames before the first count as black (xpsnr_score.h). */
        CHECK_CUDA_RETURN(cu_f, cuMemsetD8Async(s->history->data, 0, s->history->size, pic_stream));
    } else {
        CHECK_CUDA_RETURN(cu_f, cuStreamWaitEvent(pic_stream, s->lc.submit, CU_EVENT_WAIT_DEFAULT));
    }

    const XpsnrGeometry *g = &s->geometry;
    CUdeviceptr history = s->history->data;
    CUdeviceptr sums = (CUdeviceptr)s->rb.device->data;
    unsigned cur_slot = index % XPSNR_CUDA_HISTORY_SLOTS;
    unsigned width = g->width, height = g->height, block = g->block;
    int second_order = s->second_order;
    void *params[] = {(void *)ref_pic, (void *)dist_pic, &history, &cur_slot, &width,
                      &height, &block, &second_order, &sums};
    CHECK_CUDA_RETURN(cu_f, cuLaunchKernel(s->func, g->blocks_x, g->blocks_y, 1, XPSNR_CUDA_BLOCK_X,
                                           XPSNR_CUDA_BLOCK_Y, 1, 0, pic_stream, params, NULL));

    CHECK_CUDA_RETURN(cu_f, cuEventRecord(s->lc.submit, pic_stream));
    CHECK_CUDA_RETURN(cu_f, cuStreamWaitEvent(s->lc.str, s->lc.submit, CU_EVENT_WAIT_DEFAULT));
    CHECK_CUDA_RETURN(cu_f, cuMemcpyDtoHAsync(s->rb.host_pinned, sums, s->rb.bytes, s->lc.str));
    return vmaf_cuda_kernel_submit_post_record(&s->lc, fex->cu_state);
}

static const char *const feature_names[XPSNR_PLANES] = {"xpsnr_y", "xpsnr_cb", "xpsnr_cr"};

static int collect_fex_cuda(VmafFeatureExtractor *fex, unsigned index,
                            VmafFeatureCollector *feature_collector)
{
    XpsnrStateCuda *s = fex->priv;
    const int err = vmaf_cuda_kernel_collect_wait(&s->lc, fex->cu_state);
    if (err)
        return err;
    double scores[XPSNR_PLANES];
    xpsnr_frame_scores(&s->geometry, (const uint64_t *)s->rb.host_pinned, s->weights, scores);
    for (unsigned p = 0; p < XPSNR_PLANES; p++) {
        const int e =
            vmaf_feature_collector_append(feature_collector, feature_names[p], scores[p], index);
        if (e)
            return e;
    }
    return 0;
}

static int close_fex_cuda(VmafFeatureExtractor *fex)
{
    return xpsnr_cuda_unwind(fex, fex->priv, 0);
}

static const char *provided_features[] = {"xpsnr_y", "xpsnr_cb", "xpsnr_cr", NULL};

// NOLINTNEXTLINE(misc-use-internal-linkage): registered in feature_extractor.cpp's list.
VmafFeatureExtractor vmaf_fex_xpsnr_cuda = {
    .name = "xpsnr_cuda",
    .init = init_fex_cuda,
    .submit = submit_fex_cuda,
    .collect = collect_fex_cuda,
    .close = close_fex_cuda,
    .options = options,
    .priv_size = sizeof(XpsnrStateCuda),
    .provided_features = provided_features,
    /* Every frame, in order, as the CPU extractor. */
    .flags = VMAF_FEATURE_EXTRACTOR_CUDA | VMAF_FEATURE_EXTRACTOR_TEMPORAL,
    .chars =
        {
            .n_dispatches_per_frame = 1,
            .is_reduction_only = true,
            .min_useful_frame_area = 1920U * 1080U,
            .dispatch_hint = VMAF_FEATURE_DISPATCH_AUTO,
        },
};

/* NOLINTEND(modernize-use-nullptr) */
