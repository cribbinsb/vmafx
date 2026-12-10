/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * The device buffer pool and the buffer import (vmaf_device_pool.h).
 */
#include "vmaf_device_pool.h"

namespace vmaf_device
{

Driver &driver()
{
    static Driver d;
    static std::once_flag once;
    std::call_once(once, [] {
        CUdevice dev = 0;
        if (cuda_load_functions(&d.cu, nullptr) < 0 || cuvid_load_functions(&d.cuvid, nullptr) < 0) {
            d.error = "cannot load libcuda / libnvcuvid";
            return;
        }
        if (d.cu->cuInit(0) != CUDA_SUCCESS || d.cu->cuDeviceGet(&dev, 0) != CUDA_SUCCESS ||
            d.cu->cuDevicePrimaryCtxRetain(&d.ctx, dev) != CUDA_SUCCESS) {
            d.error = "no CUDA device 0";
            d.ctx = nullptr;
        }
    });
    return d;
}

ContextScope::ContextScope() { driver().cu->cuCtxPushCurrent(driver().ctx); }

ContextScope::~ContextScope()
{
    CUcontext popped = nullptr;
    driver().cu->cuCtxPopCurrent(&popped);
}

bool destroy_if_done(VmafxFence *fence)
{
    if (fence->kind != VMAFX_FENCE_CUDA_EVENT)
        return true;
    if (driver().cu->cuEventQuery(reinterpret_cast<CUevent>(fence->handle)) != CUDA_SUCCESS)
        return false;
    (void)vmafx_fence_destroy(fence, nullptr);
    *fence = VMAFX_FENCE_INIT;
    return true;
}

Pool &Pool::get()
{
    static Pool pool;
    return pool;
}

Buffer *Pool::acquire(size_t bytes, CUstream stream)
{
    Buffer *b = nullptr;
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        auto &list = free_[bytes];
        if (!list.empty()) {
            b = list.back();
            list.pop_back();
            idle_ -= bytes;
            if (b->fence.kind == VMAFX_FENCE_CUDA_EVENT)
                fenced_--;
        }
    }
    if (!b) {
        b = new Buffer;
        b->bytes = bytes;
        if (driver().cu->cuMemAlloc(&b->ptr, bytes) != CUDA_SUCCESS) {
            delete b;
            return nullptr;
        }
    }
    if (b->fence.kind == VMAFX_FENCE_CUDA_EVENT) {
        driver().cu->cuStreamWaitEvent(stream, reinterpret_cast<CUevent>(b->fence.handle), 0);
        (void)vmafx_fence_destroy(&b->fence, nullptr);
        b->fence = VMAFX_FENCE_INIT;
    }
    return b;
}

void Pool::sweep_locked()
{
    const ContextScope scope;
    for (auto &entry : free_) {
        for (Buffer *b : entry.second) {
            if (b->fence.kind == VMAFX_FENCE_CUDA_EVENT && destroy_if_done(&b->fence))
                fenced_--;
        }
    }
}

size_t Pool::fenced()
{
    const std::lock_guard<std::mutex> lock(mutex_);
    return fenced_;
}

void Pool::released(void *user) { get().give_back(static_cast<Buffer *>(user)); }

void Pool::give_back(Buffer *b)
{
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        if (idle_ + b->bytes <= kIdleBytes) {
            free_[b->bytes].push_back(b);
            idle_ += b->bytes;
            if (b->fence.kind == VMAFX_FENCE_CUDA_EVENT && ++fenced_ >= kFenceSweepAt)
                sweep_locked();
            return;
        }
    }
    const ContextScope scope;
    if (b->fence.kind == VMAFX_FENCE_CUDA_EVENT) {
        (void)vmafx_fence_wait(&b->fence, UINT64_MAX, nullptr);
        (void)vmafx_fence_destroy(&b->fence, nullptr);
    }
    driver().cu->cuMemFree(b->ptr);
    delete b;
}

VmafxFrame *import_buffer(VmafxDevice *device, const Buffer *b, uint32_t pix_fmt, unsigned w,
                          unsigned h, uint32_t planes, const PlaneLayout layout[3],
                          VmafxFrameReleaseCallback release, void *user, VmafxFence *fence,
                          std::string *why)
{
    VmafxFrameImport d = VMAFX_FRAME_IMPORT_INIT;
    d.memory = VMAFX_MEMORY_DEVICE_POINTER;
    d.pix_fmt = pix_fmt;
    d.bpc = 8;
    d.w = w;
    d.h = h;
    d.n_planes = planes;
    for (uint32_t i = 0; i < planes; i++) {
        d.plane[i].handle = static_cast<uintptr_t>(b->ptr);
        d.plane[i].offset = layout[i].offset;
        d.plane[i].pitch = layout[i].pitch;
        d.plane[i].size = b->bytes;
    }
    d.release = release;
    d.user = user;
    VmafxFrame *frame = nullptr;
    VmafxError *err = nullptr;
    if (vmafx_frame_import(device, &d, &frame, &err) != VMAFX_OK) {
        *why = std::string("import: ") + vmafx_error_message(err);
        vmafx_error_free(err);
        return nullptr;
    }
    if (fence && vmafx_frame_release_fence(frame, VMAFX_FENCE_CUDA_EVENT, fence, &err) != VMAFX_OK) {
        *why = std::string("release fence: ") + vmafx_error_message(err);
        vmafx_error_free(err);
        /* The frame is kept (leaked): dropping it would hand the buffer back
         * through `release` while the caller still owns it. The run fails. */
        return nullptr;
    }
    return frame;
}

} // namespace vmaf_device
