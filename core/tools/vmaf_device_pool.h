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

/* The primary context current on this thread for the object's lifetime;
 * `pushed()` false when there is no usable driver or the push failed (then
 * nothing is popped). */
class ContextScope
{
  public:
    /* `fault`: a VMAFX_FAULT point that fails the push (tests). */
    explicit ContextScope(const char *fault = nullptr);
    ~ContextScope();
    bool pushed() const { return pushed_; }
    ContextScope(const ContextScope &) = delete;
    ContextScope &operator=(const ContextScope &) = delete;

  private:
    bool pushed_ = false;
};

/* A driver this process can use: loaded, with device 0's primary context. */
bool driver_usable();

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
    /* Free every idle buffer whose reader is done; a buffer whose fence failed
     * stays withheld (the primary context must be current). */
    void release_idle();
    /* A VmafxFrameReleaseCallback: `user` is the Buffer. */
    static void released(void *user);
    /* Idle buffers still holding a release fence (the long-run check). */
    size_t fenced();

  private:
    /* A new buffer of `bytes`; nullptr when the device has no memory. */
    static Buffer *acquire_new(size_t bytes);
    /* Destroy the completed release fences of idle buffers (mutex_ held): a
     * fence holds one of VMAFx's 4,096 release-event slots until destroyed
     * (cuda/import_fence.c), and idle buffers would otherwise keep theirs
     * until reused (2026-12-10: a 5,810-stream pass ran out at ~1,400). */
    void sweep_locked();

    /* 1 GiB: at 3 GiB, with the other caches, a server held 21.6 GB and starved
     * the card's other users (2026-12-11). */
    static constexpr size_t kIdleBytes = size_t{1} << 30;
    /* Idle buffers holding a fence that trigger a sweep. */
    static constexpr size_t kFenceSweepAt = 64;
    std::mutex mutex_;
    std::map<size_t, std::vector<Buffer *>> free_;
    size_t idle_ = 0;
    size_t fenced_ = 0;
};

/* Fault injection for the failure-path tests (tests only):
 * VMAFX_FAULT=POINT:N[,POINT:N...] makes the N-th call at each POINT
 * (process-wide, counted from 1) report a failure, once. Points: nvdec_luma_copy,
 * nvdec_chroma_copy, nvdec_sync, nvdec_drain, nvdec_unmap, nvdec_lane_sync,
 * nvdec_parser_destroy, ref_luma_copy, ref_chroma_copy, ref_sync, ref_drain,
 * ref_lane_sync, pool_wait; close_sync (libvmaf's close, resource_cache.h). */
bool inject_fault(const char *point);

/* A resource whose last writer's completion could not be established after a
 * CUDA failure: kept out of circulation for good (deliberately leaked) and
 * counted, so no other run can be handed a buffer, lane or staging a copy may
 * still write. */
void withhold(const char *what);
size_t withheld();

/* An idle server (no run for a while, vmaf_serve.cpp) gives back what it keeps
 * between runs: idle buffers, lanes, pinned staging, decoder sessions, and the
 * reference cache down to its idle floor (vmaf_reference.cpp). */
bool release_idle(); /* false: the context push failed, nothing was released */

/* Whether a `--serve` process keeps a kind of per-run resource for the next
 * run: on unless `env` is "0" (VMAFX_REUSE_STREAMS, VMAFX_REUSE_DECODERS; the
 * off switches exist so each saving can be measured on its own). */
bool reuse_enabled(const char *env);

/* A device input's CUDA stream and its blocking-sync event. Creating and
 * destroying them per run stalls every other run of a server: the create and
 * destroy calls take device-wide driver locks (2026-12-11 traces: the GPU
 * idles 5x as often while such calls are in progress), so a server keeps them
 * (VMAFX_REUSE_STREAMS). A lane goes back idle, its work complete. */
struct Lane {
    CUstream stream = nullptr;
    CUevent done = nullptr;
};

class LanePool
{
  public:
    static LanePool &get();
    /* A lane; false when the driver has none (the primary context must be
     * current). */
    bool acquire(Lane *lane);
    /* Back to the pool after its work completes; destroyed past kIdle. */
    void give_back(Lane lane);
    size_t idle();
    /* Destroy every idle lane (the primary context must be current). */
    void release_idle();

  private:
    static constexpr size_t kIdle = 64;
    std::mutex mutex_;
    std::vector<Lane> free_;
};

/* Pinned host memory (the reference's staging), kept across runs: cuMemFreeHost
 * synchronises the device (VMAFX_REUSE_STREAMS). */
class HostPool
{
  public:
    static HostPool &get();
    /* At least `bytes` of pinned memory, its size in `*got`; nullptr on failure
     * (the primary context must be current). */
    void *acquire(size_t bytes, size_t *got);
    void give_back(void *ptr, size_t bytes);
    /* Free every idle buffer. */
    void release_idle();

  private:
    static constexpr size_t kIdleBytes = size_t{256} << 20;
    std::mutex mutex_;
    std::multimap<size_t, void *> free_;
    size_t idle_ = 0;
};

/* A release fence's state by VMAFx's own wait (never a raw cuEventQuery,
 * which takes an event not recorded yet for complete). */
enum class FenceState { Done, Pending, Failed };
FenceState fence_state(VmafxFence *fence);

/* Destroy `fence` if it has completed; true when destroyed (the primary
 * context must be current). */
bool destroy_if_done(VmafxFence *fence);

/* Wait for `fence`, then destroy it; false (the fence kept) when the wait
 * failed: whatever it guards may still be read. */
bool wait_and_destroy(VmafxFence *fence);

/* One plane of a buffer: bytes from its start, and its row pitch. */
struct PlaneLayout {
    size_t offset;
    size_t pitch;
};

/* A frame over `b` (planes as `layout`) on `device`. `release(user)` runs
 * when its last reference is gone; `fence`, when not NULL, receives the
 * frame's release event. NULL and `why` set on a failure, with `*in_use` set:
 * the import may have queued reads of the buffer that nothing waits for, so
 * the caller withholds it (never reuses it). */
VmafxFrame *import_buffer(VmafxDevice *device, const Buffer *b, uint32_t pix_fmt, unsigned w,
                          unsigned h, uint32_t planes, const PlaneLayout layout[3],
                          VmafxFrameReleaseCallback release, void *user, VmafxFence *fence,
                          bool *in_use, std::string *why);

} // namespace vmaf_device

#endif /* VMAF_DEVICE_POOL_H_ */
