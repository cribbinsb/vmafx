/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * The device buffer pool and the buffer import (vmaf_device_pool.h).
 */
#include "vmaf_device_pool.h"

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>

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

bool driver_usable()
{
    const Driver &d = driver();
    return d.error.empty() && d.cu && d.cuvid && d.ctx;
}

ContextScope::ContextScope(const char *fault)
{
    pushed_ = driver_usable() && !(fault && inject_fault(fault)) &&
              driver().cu->cuCtxPushCurrent(driver().ctx) == CUDA_SUCCESS;
}

ContextScope::~ContextScope()
{
    if (!pushed_)
        return;
    CUcontext popped = nullptr;
    driver().cu->cuCtxPopCurrent(&popped);
}

bool inject_fault(const char *point)
{
    static std::once_flag once;
    static std::map<std::string, long> at; /* point -> the call that fails */
    static std::map<std::string, long> seen;
    static std::mutex mutex;
    std::call_once(once, [] {
        const char *v = std::getenv("VMAFX_FAULT");
        std::string list = v ? v : "";
        size_t pos = 0;
        while (pos < list.size()) {
            const size_t end = std::min(list.find(',', pos), list.size());
            const std::string item = list.substr(pos, end - pos);
            const size_t colon = item.find(':');
            at[item.substr(0, colon)] =
                colon == std::string::npos ? 1 : std::strtol(item.c_str() + colon + 1, nullptr, 10);
            pos = end + 1;
        }
    });
    if (at.empty())
        return false;
    const auto it = at.find(point);
    if (it == at.end())
        return false;
    const std::lock_guard<std::mutex> lock(mutex);
    return it->second == 0 || ++seen[point] == it->second; /* POINT:0 fails every call */
}

namespace
{
std::atomic<size_t> withheld_count{0};
}

void withhold(const char *what)
{
    withheld_count++;
    std::fprintf(stderr, "vmaf device inputs: %s withheld after a CUDA failure (%zu so far)\n",
                 what, withheld_count.load());
}

size_t withheld() { return withheld_count.load(); }

bool release_idle()
{
    if (!driver_usable()) /* nothing of the device was kept */
        return true;
    const ContextScope scope("idle_push_pools");
    if (!scope.pushed()) /* nothing is detached: a later release retries */
        return false;
    Pool::get().release_idle();
    LanePool::get().release_idle();
    HostPool::get().release_idle();
    return true;
}

bool reuse_enabled(const char *env)
{
    const char *v = std::getenv(env);
    return !v || std::strcmp(v, "0") != 0;
}

LanePool &LanePool::get()
{
    static LanePool pool;
    return pool;
}

bool LanePool::acquire(Lane *lane)
{
    if (reuse_enabled("VMAFX_REUSE_STREAMS")) {
        const std::lock_guard<std::mutex> lock(mutex_);
        if (!free_.empty()) {
            *lane = free_.back();
            free_.pop_back();
            return true;
        }
    }
    if (driver().cu->cuStreamCreate(&lane->stream, CU_STREAM_NON_BLOCKING) != CUDA_SUCCESS) {
        lane->stream = nullptr;
        return false;
    }
    if (driver().cu->cuEventCreate(&lane->done, CU_EVENT_BLOCKING_SYNC | CU_EVENT_DISABLE_TIMING) !=
        CUDA_SUCCESS) {
        driver().cu->cuStreamDestroy(lane->stream);
        *lane = Lane{};
        return false;
    }
    return true;
}

void LanePool::give_back(Lane lane)
{
    if (!lane.stream)
        return;
    if (reuse_enabled("VMAFX_REUSE_STREAMS")) {
        const std::lock_guard<std::mutex> lock(mutex_);
        if (free_.size() < kIdle) {
            free_.push_back(lane);
            return;
        }
    }
    driver().cu->cuEventDestroy(lane.done);
    driver().cu->cuStreamDestroy(lane.stream);
}

void LanePool::release_idle()
{
    std::vector<Lane> lanes;
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        lanes.swap(free_);
    }
    for (const Lane &l : lanes) {
        driver().cu->cuEventDestroy(l.done);
        driver().cu->cuStreamDestroy(l.stream);
    }
}

size_t LanePool::idle()
{
    const std::lock_guard<std::mutex> lock(mutex_);
    return free_.size();
}

HostPool &HostPool::get()
{
    static HostPool pool;
    return pool;
}

void *HostPool::acquire(size_t bytes, size_t *got)
{
    if (reuse_enabled("VMAFX_REUSE_STREAMS")) {
        const std::lock_guard<std::mutex> lock(mutex_);
        auto it = free_.lower_bound(bytes);
        if (it != free_.end()) {
            void *p = it->second;
            *got = it->first;
            idle_ -= it->first;
            free_.erase(it);
            return p;
        }
    }
    void *p = nullptr;
    if (driver().cu->cuMemHostAlloc(&p, bytes, 0) != CUDA_SUCCESS)
        return nullptr;
    *got = bytes;
    return p;
}

void HostPool::release_idle()
{
    std::multimap<size_t, void *> idle;
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        idle.swap(free_);
        idle_ = 0;
    }
    for (const auto &kv : idle)
        driver().cu->cuMemFreeHost(kv.second);
}

void HostPool::give_back(void *ptr, size_t bytes)
{
    if (!ptr)
        return;
    if (reuse_enabled("VMAFX_REUSE_STREAMS")) {
        const std::lock_guard<std::mutex> lock(mutex_);
        if (idle_ + bytes <= kIdleBytes) {
            free_.emplace(bytes, ptr);
            idle_ += bytes;
            return;
        }
    }
    driver().cu->cuMemFreeHost(ptr);
}

FenceState fence_state(VmafxFence *fence)
{
    if (fence->kind != VMAFX_FENCE_CUDA_EVENT)
        return FenceState::Done;
    /* VMAFx's own zero-timeout wait, not a raw cuEventQuery: an event handed
     * out but not recorded yet reports complete to the driver, and VMAFx
     * answers "pending" for it (cuda/import_fence.c). */
    const VmafxStatus st = vmafx_fence_wait(fence, 0, nullptr);
    return st == VMAFX_OK ? FenceState::Done :
           st == VMAFX_PENDING ? FenceState::Pending : FenceState::Failed;
}

bool destroy_if_done(VmafxFence *fence)
{
    if (fence->kind != VMAFX_FENCE_CUDA_EVENT)
        return true;
    if (fence_state(fence) != FenceState::Done)
        return false;
    (void)vmafx_fence_destroy(fence, nullptr);
    *fence = VMAFX_FENCE_INIT;
    return true;
}

bool wait_and_destroy(VmafxFence *fence)
{
    if (fence->kind != VMAFX_FENCE_CUDA_EVENT)
        return true;
    if (vmafx_fence_wait(fence, UINT64_MAX, nullptr) != VMAFX_OK)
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

Buffer *Pool::acquire_new(size_t bytes)
{
    auto *b = new Buffer;
    b->bytes = bytes;
    if (driver().cu->cuMemAlloc(&b->ptr, bytes) != CUDA_SUCCESS) {
        delete b;
        return nullptr;
    }
    return b;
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
    if (!b)
        return acquire_new(bytes);
    if (b->fence.kind == VMAFX_FENCE_CUDA_EVENT) {
        /* The writer waits for the last reader. An idle buffer's fence was
         * recorded before its release callback gave it back (or its recording
         * failed, which VMAFx reports as a failed fence); a buffer whose reader
         * cannot be waited on may still be read, so it leaves circulation and a
         * new one is taken instead. */
        const FenceState state = inject_fault("pool_wait") ? FenceState::Failed : fence_state(&b->fence);
        const bool ordered =
            state == FenceState::Done ||
            (state == FenceState::Pending &&
             driver().cu->cuStreamWaitEvent(stream, reinterpret_cast<CUevent>(b->fence.handle), 0) ==
                 CUDA_SUCCESS);
        if (!ordered) {
            withhold("a pool buffer (its reader's fence could not be waited on)");
            return acquire_new(bytes);
        }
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

void Pool::release_idle()
{
    std::vector<Buffer *> idle;
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        for (auto &entry : free_)
            for (Buffer *b : entry.second)
                idle.push_back(b);
        free_.clear();
        idle_ = 0;
        fenced_ = 0;
    }
    for (Buffer *b : idle) {
        if (!wait_and_destroy(&b->fence)) {
            withhold("an idle pool buffer (its reader's fence failed)");
            continue;
        }
        driver().cu->cuMemFree(b->ptr);
        delete b;
    }
}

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
    if (!wait_and_destroy(&b->fence)) { /* its reader may still run: never freed */
        withhold("an idle pool buffer (its reader's fence failed)");
        return;
    }
    driver().cu->cuMemFree(b->ptr);
    delete b;
}

VmafxFrame *import_buffer(VmafxDevice *device, const Buffer *b, uint32_t pix_fmt, unsigned w,
                          unsigned h, uint32_t planes, const PlaneLayout layout[3],
                          VmafxFrameReleaseCallback release, void *user, VmafxFence *fence,
                          bool *in_use, std::string *why)
{
    *in_use = false;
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
        /* A failed import may already have queued reads of the buffer on the
         * library's stream (the NV12 chroma split) that its cleanup does not
         * wait for, and the error does not say how far it got: the caller
         * withholds the buffer. */
        *in_use = true;
        return nullptr;
    }
    if (fence && (inject_fault("release_fence") ||
                  vmafx_frame_release_fence(frame, VMAFX_FENCE_CUDA_EVENT, fence, &err) != VMAFX_OK)) {
        *why = std::string("release fence: ") + (err ? vmafx_error_message(err) : "injected fault");
        vmafx_error_free(err);
        /* The frame is kept (leaked): dropping it would hand the buffer back
         * through `release` while the caller still owns it. The import may
         * have queued work on the buffer (the chroma split), so the caller
         * must not reuse it either. The run fails. */
        *in_use = true;
        return nullptr;
    }
    return frame;
}

} // namespace vmaf_device
