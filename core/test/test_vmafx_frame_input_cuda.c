/**
 *
 *  Copyright 2026 Lusoris
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/*
 * Device frames that already match a model's conversion_target are scored in
 * place (ADR-2093, ADR-2094). A CUDA pool frame carries the VmafxFrameDesc
 * colour it was created with; a pool whose colour is the target submits
 * without a host conversion, while a pool that would need a conversion is
 * refused with VMAFX_E_NOTSUP instead of being copied to the host.
 *
 * Needs a CUDA device (skipped without one).
 */

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "conversion_target_model.h"
#include "mu_table.h"
#include "test.h"
#include "vmafx/frame_import_hooks.h"
#include "vmafx/internal.h"
#include "vmafx/vmafx.h"
#include "cuda/vmafx_cuda_internal.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` and the
 * required Windows builds compile this TU with cl.exe (C2065). ADR-1138. */

enum { W = 176, H = 144, BPC = 10, POOL = 2 };

#define MODEL_FILE "test_vmafx_frame_input_cuda_model.json"

static const VmafxColor target = {VMAFX_COLOR_RANGE_LIMITED, VMAFX_COLOR_PRIMARIES_BT2020,
                                  VMAFX_COLOR_TRC_SMPTE2084, VMAFX_COLOR_MATRIX_ICTCP};
static const VmafxColor pq_ncl = {VMAFX_COLOR_RANGE_LIMITED, VMAFX_COLOR_PRIMARIES_BT2020,
                                  VMAFX_COLOR_TRC_SMPTE2084, VMAFX_COLOR_MATRIX_BT2020_NCL};

static VmafxFrameDesc colour_desc(const VmafxColor *color)
{
    VmafxFrameDesc d = VMAFX_FRAME_DESC_INIT;
    d.pix_fmt = VMAFX_PIXEL_FORMAT_YUV420P;
    d.bpc = BPC;
    d.w = W;
    d.h = H;
    d.color = *color;
    return d;
}

/* A CUDA device, or NULL when the machine has none. */
static VmafxDevice *open_cuda_device(void)
{
    uint32_t count = 0;
    if (vmafx_device_count(VMAFX_BACKEND_CUDA, &count, NULL) != VMAFX_OK || count == 0) {
        return NULL;
    }
    VmafxDeviceDesc desc = VMAFX_DEVICE_DESC_INIT;
    desc.backend = VMAFX_BACKEND_CUDA;
    desc.index = 0;
    VmafxDevice *device = NULL;
    return vmafx_device_create(&desc, &device, NULL) == VMAFX_OK ? device : NULL;
}

/* A context whose model converts to `target`. */
static VmafxContext *target_context(VmafxDevice *device)
{
    VmafxModel *model = NULL;
    const int written = conversion_target_model_write(MODEL_FILE);
    const VmafxStatus loaded =
        written == 0 ? vmafx_model_load_file(NULL, MODEL_FILE, &model, NULL) : VMAFX_E_IO;
    const bool removed = written == 0 && remove(MODEL_FILE) == 0;
    VmafxContext *context = NULL;
    if (loaded == VMAFX_OK && removed && model &&
        vmafx_context_create(NULL, &context, NULL) == VMAFX_OK) {
        if (vmafx_context_use_device(context, device, NULL) != VMAFX_OK ||
            vmafx_context_use_model(context, model, NULL) != VMAFX_OK) {
            (void)vmafx_context_destroy(context, NULL);
            context = NULL;
        }
    }
    vmafx_model_unref(model);
    return context;
}

/* Fill a pool frame's device planes with an in-range constant. */
static int fill_device_frame(VmafxDevice *device, VmafxFrame *frame)
{
    VmafxCudaDevice *const dev = vmafx_cuda_dev(device);
    VmafxFramePlanes planes = VMAFX_FRAME_PLANES_INIT;
    if (vmafx_frame_planes(frame, &planes, NULL) != VMAFX_OK || vmafx_cuda_push(dev) != 0) {
        return -1;
    }
    int err = 0;
    for (uint32_t p = 0; !err && p < planes.n_planes && p < 3u; p++) {
        const size_t bytes = (size_t)planes.stride[p] * planes.h[p];
        if (bytes && dev->state.f->cuMemsetD8Async((CUdeviceptr)(uintptr_t)planes.data[p], 1, bytes,
                                                   dev->state.str) != CUDA_SUCCESS) {
            err = -1;
        }
    }
    if (!err && dev->state.f->cuStreamSynchronize(dev->state.str) != CUDA_SUCCESS) {
        err = -1;
    }
    return vmafx_cuda_pop(dev, err);
}

static char *test_device_pool_keeps_desc_colour(void)
{
    VmafxDevice *const device = open_cuda_device();
    if (!device) {
        (void)fprintf(stderr, "[skip: no CUDA device] ");
        mu_skipped = 1;
        return NULL;
    }
    const VmafxFrameDesc desc = colour_desc(&target);
    VmafxFramePool *pool = NULL;
    mu_assert("pool", vmafx_frame_pool_create(device, &desc, POOL, &pool, NULL) == VMAFX_OK);
    VmafxFrame *frame = NULL;
    mu_assert("acquire", vmafx_frame_pool_acquire(pool, &frame, NULL) == VMAFX_OK);
    mu_assert("range", frame->color.range == target.range);
    mu_assert("primaries", frame->color.primaries == target.primaries);
    mu_assert("trc", frame->color.trc == target.trc);
    mu_assert("matrix", frame->color.matrix == target.matrix);
    vmafx_frame_unref(frame);
    vmafx_frame_pool_destroy(pool);
    vmafx_device_unref(device);
    return NULL;
}

/* Acquire a target-coloured pool pair, fill it, and submit it in place. */
static char *check_target_pool_submission(VmafxDevice *device, VmafxContext *context)
{
    const VmafxFrameDesc desc = colour_desc(&target);
    VmafxFramePool *pool = NULL;
    mu_assert("pool", vmafx_frame_pool_create(device, &desc, POOL, &pool, NULL) == VMAFX_OK);
    VmafxFrame *ref = NULL;
    VmafxFrame *dist = NULL;
    mu_assert("acquire", vmafx_frame_pool_acquire(pool, &ref, NULL) == VMAFX_OK &&
                             vmafx_frame_pool_acquire(pool, &dist, NULL) == VMAFX_OK);
    mu_assert("fill", fill_device_frame(device, ref) == 0 && fill_device_frame(device, dist) == 0);
    VmafxError *error = NULL;
    vmafx_test_reset_counters();
    const VmafxStatus status = vmafx_submit(context, ref, dist, 0, &error);
    vmafx_error_free(error);
    mu_assert("target frame scored in place", status == VMAFX_OK);
    mu_assert("target frame took no host copy", vmafx_test_host_copies() == 0u);
    vmafx_frame_pool_destroy(pool);
    return NULL;
}

static char *test_device_pool_target_submits_in_place(void)
{
    VmafxDevice *const device = open_cuda_device();
    if (!device) {
        (void)fprintf(stderr, "[skip: no CUDA device] ");
        mu_skipped = 1;
        return NULL;
    }
    VmafxContext *const context = target_context(device);
    mu_assert("context", context != NULL);
    mu_assert_msg(check_target_pool_submission(device, context));
    mu_assert("flush", vmafx_flush(context, NULL) == VMAFX_OK);
    mu_assert("destroy", vmafx_context_destroy(context, NULL) == VMAFX_OK);
    vmafx_device_unref(device);
    return NULL;
}

static char *test_device_pool_needing_conversion_is_refused(void)
{
    VmafxDevice *const device = open_cuda_device();
    if (!device) {
        (void)fprintf(stderr, "[skip: no CUDA device] ");
        mu_skipped = 1;
        return NULL;
    }
    VmafxContext *const context = target_context(device);
    mu_assert("context", context != NULL);
    const VmafxFrameDesc desc = colour_desc(&pq_ncl);
    VmafxFramePool *pool = NULL;
    mu_assert("pool", vmafx_frame_pool_create(device, &desc, POOL, &pool, NULL) == VMAFX_OK);
    VmafxFrame *ref = NULL;
    VmafxFrame *dist = NULL;
    mu_assert("acquire", vmafx_frame_pool_acquire(pool, &ref, NULL) == VMAFX_OK &&
                             vmafx_frame_pool_acquire(pool, &dist, NULL) == VMAFX_OK);
    mu_assert("fill", fill_device_frame(device, ref) == 0 && fill_device_frame(device, dist) == 0);
    VmafxError *error = NULL;
    vmafx_test_reset_counters();
    const VmafxStatus status = vmafx_submit(context, ref, dist, 0, &error);
    vmafx_error_free(error);
    mu_assert("device conversion refused", status == VMAFX_E_NOTSUP);
    mu_assert("refusal took no host copy", vmafx_test_host_copies() == 0u);
    mu_assert("destroy", vmafx_context_destroy(context, NULL) == VMAFX_OK);
    vmafx_frame_pool_destroy(pool);
    vmafx_device_unref(device);
    return NULL;
}

static const MuTest tests[] = {
    MU_TEST(test_device_pool_keeps_desc_colour),
    MU_TEST(test_device_pool_target_submits_in_place),
    MU_TEST(test_device_pool_needing_conversion_is_refused),
};

/* Run the device frame input tests and return the first failure message, or NULL. */
char *run_tests(void)
{
    return mu_run_table(tests, MU_TABLE_LEN(tests));
}

/* NOLINTEND(modernize-use-nullptr) */
