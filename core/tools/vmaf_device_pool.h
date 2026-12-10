/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * Device memory of the CLI's device inputs (vmaf_nvdec.h, vmaf_reference.h):
 * the driver's entry points, a process-wide pool of device buffers (a
 * `--serve` process keeps them across runs), and the import of a buffer as a
 * VMAFx frame.
 *
 * A buffer imported as a frame comes back through the frame's release
 * callback, with the frame's release event in `fence`; the next writer of the
 * buffer makes its stream wait on that event, so it never overwrites a picture
 * a kernel still reads.
 */
#ifndef VMAF_DEVICE_POOL_H_
#define VMAF_DEVICE_POOL_H_

#include <cstddef>
#include <cstdint>
#include <map>
#include <mutex>
#include <string>
#include <vector>

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
#include <ffnvcodec/dynlink_loader.h>
#pragma GCC diagnostic pop

#include "vmafx/libvmaf_bridge.h"
#include "vmafx/vmafx.h"

namespace vmaf_device
{

/* Row pitch of every buffer plane: the extractors bind planes whose rows are
 * 8-byte aligned (import_frame.c); 256 is cuMemAlloc's alignment. */
constexpr size_t kPitchAlign = 256;

inline size_t align_up(size_t v, size_t a) { return (v + a - 1) / a * a; }

/* The driver's CUDA and NVDEC entry points, loaded once per process, and
 * device 0's primary context (libvmaf's). `error` is set when unusable. */
struct Driver {
    CudaFunctions *cu = nullptr;
    CuvidFunctions *cuvid = nullptr;
    CUcontext ctx = nullptr;
    std::string error;
};
Driver &driver();

/* The primary context current on this thread for the object's lifetime. */
class ContextScope
{
  public:
    ContextScope();
    ~ContextScope();
    ContextScope(const ContextScope &) = delete;
    ContextScope &operator=(const ContextScope &) = delete;
};

struct Buffer {
    CUdeviceptr ptr = 0;
    size_t bytes = 0;
    VmafxFence fence = VMAFX_FENCE_INIT; /* release event of the last frame over it */
};

class Pool
{
  public:
    static Pool &get();
    /* A buffer of `bytes` that `stream` may write (it waits for the last
     * reader); nullptr when the device has no memory. */
    Buffer *acquire(size_t bytes, CUstream stream);
    /* Back to the pool; freed when the idle buffers pass kIdleBytes. */
    void give_back(Buffer *b);
    /* A VmafxFrameReleaseCallback: `user` is the Buffer. */
    static void released(void *user);
    /* Idle buffers still holding a release fence (the long-run check). */
    size_t fenced();

  private:
    /* Destroy the completed release fences of idle buffers (mutex_ held): a
     * fence holds one of VMAFx's 4,096 release-event slots until destroyed
     * (cuda/import_fence.c), and idle buffers would otherwise keep theirs
     * until reused (2026-12-10: a 5,810-stream pass ran out at ~1,400). */
    void sweep_locked();

    static constexpr size_t kIdleBytes = size_t{1} << 30;
    /* Idle buffers holding a fence that trigger a sweep. */
    static constexpr size_t kFenceSweepAt = 64;
    std::mutex mutex_;
    std::map<size_t, std::vector<Buffer *>> free_;
    size_t idle_ = 0;
    size_t fenced_ = 0;
};

/* Destroy `fence` if its event has completed; true when destroyed (the
 * primary context must be current). */
bool destroy_if_done(VmafxFence *fence);

/* One plane of a buffer: bytes from its start, and its row pitch. */
struct PlaneLayout {
    size_t offset;
    size_t pitch;
};

/* A frame over `b` (planes as `layout`) on `device`. `release(user)` runs
 * when its last reference is gone; `fence`, when not NULL, receives the
 * frame's release event. NULL and `why` set on a failure; the buffer is then
 * still the caller's. */
VmafxFrame *import_buffer(VmafxDevice *device, const Buffer *b, uint32_t pix_fmt, unsigned w,
                          unsigned h, uint32_t planes, const PlaneLayout layout[3],
                          VmafxFrameReleaseCallback release, void *user, VmafxFence *fence,
                          std::string *why);

} // namespace vmaf_device

#endif /* VMAF_DEVICE_POOL_H_ */
