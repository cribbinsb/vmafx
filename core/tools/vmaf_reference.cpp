/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * Reference pictures on the device, and the process-wide cache of them
 * (vmaf_reference.h).
 *
 * A cached picture is read only: many runs import the same buffer at once.
 * Each import's release event is kept with its entry; an entry is evicted
 * only when no frame over it is alive, and its buffer goes back to the pool
 * only after every recorded event has completed.
 */
#include "vmaf_reference.h"

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <list>
#include <unordered_map>

#include "vmaf_device_pool.h"

namespace
{

using vmaf_device::Buffer;
using vmaf_device::ContextScope;
using vmaf_device::driver;
using vmaf_device::PlaneLayout;
using vmaf_device::Pool;

constexpr size_t kDefaultCacheMib = 8192;
/* What an idle server keeps of the cache (VMAFX_REFERENCE_CACHE_IDLE_MIB): the most
 * recently used pictures, so a pass that resumes soon still finds its clip. */
constexpr size_t kDefaultIdleMib = 2048;

/* One reference picture on the device. `users`: live frames over it. */
struct Entry {
    Buffer *buffer = nullptr;
    std::string key; /* empty: not cached, freed with its last frame */
    unsigned users = 0;
    std::vector<VmafxFence> fences;
    std::list<Entry *>::iterator lru;
};

class Cache
{
  public:
    static Cache &get()
    {
        static Cache cache;
        return cache;
    }

    /* The cached picture `key`, held for one more frame; nullptr on a miss. */
    Entry *find(const std::string &key)
    {
        if (budget_ == 0)
            return nullptr;
        const std::lock_guard<std::mutex> lock(mutex_);
        auto it = map_.find(key);
        if (it == map_.end())
            return nullptr;
        Entry *e = it->second;
        lru_.splice(lru_.begin(), lru_, e->lru);
        e->users++;
        return e;
    }

    /* `b` as picture `key` (empty: uncached), held for one frame. Another
     * run's copy of the same picture wins; `b` then goes back to the pool. */
    Entry *add(const std::string &key, Buffer *b)
    {
        auto *fresh = new Entry;
        fresh->buffer = b;
        fresh->users = 1;
        if (budget_ == 0 || key.empty() || b->bytes > budget_)
            return fresh;
        std::vector<Entry *> evicted;
        Entry *result = fresh;
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            auto it = map_.find(key);
            if (it != map_.end()) {
                result = it->second;
                result->users++;
                lru_.splice(lru_.begin(), lru_, result->lru);
            } else {
                for (auto victim = lru_.end(); bytes_ + b->bytes > budget_ && victim != lru_.begin();) {
                    --victim;
                    Entry *v = *victim;
                    if (v->users)
                        continue;
                    victim = lru_.erase(victim);
                    map_.erase(v->key);
                    bytes_ -= v->buffer->bytes;
                    evicted.push_back(v);
                }
                if (bytes_ + b->bytes <= budget_) {
                    fresh->key = key;
                    lru_.push_front(fresh);
                    fresh->lru = lru_.begin();
                    map_[key] = fresh;
                    bytes_ += b->bytes;
                }
            }
        }
        for (Entry *v : evicted)
            destroy(v);
        if (result != fresh) {
            Pool::get().give_back(b);
            delete fresh;
        }
        return result;
    }

    /* Keep the release event of a frame over `e`. Completed fences are
     * destroyed as they are found: each holds one of VMAFx's 4,096
     * release-event slots until destroyed (cuda/import_fence.c), and the
     * thousands of cached pictures of a long pass ran them out (2026-12-10).
     * When more than kFenceSweepAt are held, every entry is swept. */
    void keep_fence(Entry *e, const VmafxFence &fence)
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        prune_locked(e);
        e->fences.push_back(fence);
        if (++fences_ >= kFenceSweepAt) {
            for (auto &kv : map_)
                prune_locked(kv.second);
        }
    }

    /* Evict unused pictures, least recently used first, until the cache holds at
     * most `floor` bytes (an idle server, vmaf_serve.cpp). The caller has the
     * primary context current. */
    void shrink(size_t floor)
    {
        std::vector<Entry *> evicted;
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            for (auto victim = lru_.end(); bytes_ > floor && victim != lru_.begin();) {
                --victim;
                Entry *v = *victim;
                if (v->users)
                    continue;
                victim = lru_.erase(victim);
                map_.erase(v->key);
                bytes_ -= v->buffer->bytes;
                evicted.push_back(v);
            }
        }
        for (Entry *v : evicted)
            destroy_current(v);
    }

    static size_t idle_floor()
    {
        const char *mib = std::getenv("VMAFX_REFERENCE_CACHE_IDLE_MIB");
        return (mib ? std::strtoull(mib, nullptr, 10) : kDefaultIdleMib) << 20;
    }

    /* Fences of the frames alive and of the cache (for the long-run test). */
    size_t fences_held()
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return fences_;
    }

    /* A frame's release callback: `user` is the Entry. */
    static void released(void *user)
    {
        auto *e = static_cast<Entry *>(user);
        Cache &cache = get();
        bool drop = false;
        {
            const std::lock_guard<std::mutex> lock(cache.mutex_);
            drop = --e->users == 0 && e->key.empty();
        }
        if (drop)
            destroy(e);
    }

  private:
    static constexpr size_t kFenceSweepAt = 256;

    /* Destroy e's completed fences (mutex_ held, context current or pushed). */
    void prune_locked(Entry *e)
    {
        const ContextScope scope;
        auto &f = e->fences;
        for (size_t i = 0; i < f.size();) {
            if (vmaf_device::destroy_if_done(&f[i])) {
                f[i] = f.back();
                f.pop_back();
                fences_--;
            } else {
                i++;
            }
        }
    }

    Cache()
    {
        const char *mib = std::getenv("VMAFX_REFERENCE_CACHE_MIB");
        budget_ = (mib ? std::strtoull(mib, nullptr, 10) : kDefaultCacheMib) << 20;
    }

    /* Wait for the readers, then hand the buffer back. */
    static void destroy(Entry *e)
    {
        const ContextScope scope;
        if (!scope.pushed()) { /* the fences cannot be waited on: keep the buffer away */
            vmaf_device::withhold("a cached reference picture (no CUDA context to wait on)");
            return;
        }
        destroy_current(e);
    }

    /* destroy() with the primary context already current. */
    static void destroy_current(Entry *e)
    {
        {
            const std::lock_guard<std::mutex> lock(get().mutex_);
            get().fences_ -= e->fences.size();
        }
        bool settled = true;
        for (VmafxFence &f : e->fences)
            settled = vmaf_device::wait_and_destroy(&f) && settled;
        if (!settled) { /* a reader's fence failed: it may still read the buffer */
            vmaf_device::withhold("a cached reference picture (a reader's fence failed)");
            return;
        }
        Pool::get().give_back(e->buffer);
        delete e;
    }

    std::mutex mutex_;
    std::unordered_map<std::string, Entry *> map_;
    std::list<Entry *> lru_; /* most recent first */
    size_t bytes_ = 0;
    size_t budget_ = 0;
    size_t fences_ = 0;
};

class ReferenceInputImpl final : public ReferenceInput
{
  public:
    ~ReferenceInputImpl() override
    {
        /* The long-run check reads these from the server log: both stay
         * bounded over any number of runs. */
        if (std::getenv("VMAFX_REPORT_FENCES"))
            std::fprintf(stderr, "vmaf device inputs: %zu cache fences, %zu idle pool fences\n",
                         Cache::get().fences_held(), Pool::get().fenced());
        const ContextScope scope;
        /* The lane and the staging go back only when every upload on the lane is
         * known complete (each upload waited, so this is cheap). */
        const bool idle = !lane_bad_ && (!lane_.stream ||
                                         (!vmaf_device::inject_fault("ref_lane_sync") &&
                                          driver().cu->cuStreamSynchronize(lane_.stream) ==
                                              CUDA_SUCCESS));
        if (idle) {
            vmaf_device::HostPool::get().give_back(staging_, staging_bytes_);
            vmaf_device::LanePool::get().give_back(lane_);
        } else if (lane_.stream) {
            vmaf_device::withhold("a reference upload lane and its staging");
        }
        if (fd_ >= 0)
            close(fd_);
    }

    bool init(const char *path, unsigned w, unsigned h, VmafxDevice *device, std::string *why)
    {
        w_ = w;
        h_ = h;
        device_ = device;
        frame_bytes_ = size_t{w} * h * 3 / 2;
        fd_ = ::open(path, O_RDONLY | O_CLOEXEC);
        struct stat st = {};
        if (fd_ < 0 || fstat(fd_, &st) != 0) {
            *why = std::string("cannot open the reference ") + path;
            return false;
        }
        if (S_ISREG(st.st_mode)) {
            frames_ = static_cast<uint64_t>(st.st_size) / frame_bytes_;
            key_ = std::to_string(st.st_dev) + ":" + std::to_string(st.st_ino) + ":" +
                   std::to_string(st.st_size) + ":" + std::to_string(st.st_mtim.tv_sec) + "." +
                   std::to_string(st.st_mtim.tv_nsec) + ":" + std::to_string(w) + "x" +
                   std::to_string(h) + ":";
        }
        const ContextScope scope;
        if (!vmaf_device::LanePool::get().acquire(&lane_) ||
            !(staging_ = vmaf_device::HostPool::get().acquire(frame_bytes_, &staging_bytes_))) {
            *why = "no stream or pinned memory for the reference";
            return false;
        }
        return true;
    }

    int next(VmafPicture *pic) override
    {
        const uint64_t index = index_++;
        if (!key_.empty() && index >= frames_)
            return 1;
        const std::string key = key_.empty() ? std::string() : key_ + std::to_string(index);
        Entry *e = key.empty() ? nullptr : Cache::get().find(key);
        if (!e) {
            const int ret = upload(index, key, &e);
            if (ret)
                return ret;
        }
        const size_t pitch_y = vmaf_device::align_up(w_, vmaf_device::kPitchAlign);
        const size_t pitch_c = vmaf_device::align_up(w_ / 2, vmaf_device::kPitchAlign);
        const PlaneLayout layout[3] = {{0, pitch_y},
                                       {pitch_y * h_, pitch_c},
                                       {pitch_y * h_ + pitch_c * (h_ / 2), pitch_c}};
        VmafxFence fence = VMAFX_FENCE_INIT;
        std::string why;
        bool in_use = false;
        VmafxFrame *frame = vmaf_device::import_buffer(device_, e->buffer, VMAFX_PIXEL_FORMAT_YUV420P,
                                                       w_, h_, 3, layout, Cache::released, e,
                                                       &fence, &in_use, &why);
        if (!frame) {
            /* An import that succeeded may still work on the buffer: the entry
             * keeps this user for good, so it is never evicted or reused. */
            if (in_use)
                vmaf_device::withhold("a reference picture buffer (imported, no release fence)");
            else
                Cache::released(e);
            return fail(why);
        }
        Cache::get().keep_fence(e, fence);
        VmafxError *err = nullptr;
        const VmafxStatus status = vmafx_frame_to_picture(frame, pic, &err);
        vmafx_frame_unref(frame);
        if (status != VMAFX_OK) {
            fail(std::string("reference picture: ") + vmafx_error_message(err));
            vmafx_error_free(err);
            return -1;
        }
        return 0;
    }

    const std::string &error() const override { return error_; }

  private:
    /* Read frame `index` and upload it into a new entry (cached as `key`). */
    int upload(uint64_t index, const std::string &key, Entry **out)
    {
        auto *dst = static_cast<uint8_t *>(staging_);
        size_t got = 0;
        while (got < frame_bytes_) {
            const ssize_t n = key_.empty() ?
                                  read(fd_, dst + got, frame_bytes_ - got) :
                                  pread(fd_, dst + got, frame_bytes_ - got,
                                        static_cast<off_t>(index * frame_bytes_ + got));
            if (n < 0)
                return fail("cannot read the reference");
            if (n == 0)
                return got == 0 ? 1 : fail("the reference ends inside a frame");
            got += static_cast<size_t>(n);
        }
        const ContextScope scope;
        const size_t pitch_y = vmaf_device::align_up(w_, vmaf_device::kPitchAlign);
        const size_t pitch_c = vmaf_device::align_up(w_ / 2, vmaf_device::kPitchAlign);
        Buffer *b = Pool::get().acquire(pitch_y * h_ + 2 * pitch_c * (h_ / 2), lane_.stream);
        if (!b)
            return fail("no device memory for a reference picture");
        const size_t src_offset[3] = {0, size_t{w_} * h_, size_t{w_} * h_ * 5 / 4};
        const size_t dst_offset[3] = {0, pitch_y * h_, pitch_y * h_ + pitch_c * (h_ / 2)};
        const size_t widths[3] = {w_, w_ / 2, w_ / 2};
        const size_t heights[3] = {h_, h_ / 2, h_ / 2};
        const size_t pitches[3] = {pitch_y, pitch_c, pitch_c};
        CUresult res = CUDA_SUCCESS;
        for (unsigned i = 0; i < 3 && res == CUDA_SUCCESS; i++) {
            CUDA_MEMCPY2D m = {};
            m.srcMemoryType = CU_MEMORYTYPE_HOST;
            m.srcHost = dst + src_offset[i];
            m.srcPitch = widths[i];
            m.dstMemoryType = CU_MEMORYTYPE_DEVICE;
            m.dstDevice = b->ptr + dst_offset[i];
            m.dstPitch = pitches[i];
            m.WidthInBytes = widths[i];
            m.Height = heights[i];
            res = vmaf_device::inject_fault(i == 0 ? "ref_luma_copy" : "ref_chroma_copy") ?
                      static_cast<CUresult>(1) :
                      driver().cu->cuMemcpy2DAsync(&m, lane_.stream);
        }
        /* a blocking wait: the thread sleeps instead of spinning */
        res = res == CUDA_SUCCESS ? driver().cu->cuEventRecord(lane_.done, lane_.stream) : res;
        if (res == CUDA_SUCCESS)
            res = vmaf_device::inject_fault("ref_sync") ? static_cast<CUresult>(1) :
                                                         driver().cu->cuEventSynchronize(lane_.done);
        if (res != CUDA_SUCCESS) {
            /* The copies already queued must be known complete before the buffer
             * or the staging is reused; if that cannot be established, the
             * buffer, the staging and the lane leave circulation. */
            /* Drained even when no copy was queued: the lane holds the wait for
             * the buffer's last reader (Pool::acquire). */
            const bool settled = !vmaf_device::inject_fault("ref_drain") &&
                                 driver().cu->cuStreamSynchronize(lane_.stream) == CUDA_SUCCESS;
            if (settled) {
                Pool::get().give_back(b);
            } else {
                vmaf_device::withhold("a reference picture buffer");
                lane_bad_ = true;
            }
            return fail("reference upload failed");
        }
        *out = Cache::get().add(key, b);
        return 0;
    }

    int fail(const std::string &why)
    {
        if (error_.empty())
            error_ = why;
        return -1;
    }

    unsigned w_ = 0, h_ = 0;
    size_t frame_bytes_ = 0;
    uint64_t frames_ = 0;
    uint64_t index_ = 0;
    int fd_ = -1;
    std::string key_; /* empty: not a regular file, never cached */
    VmafxDevice *device_ = nullptr;
    vmaf_device::Lane lane_; /* the upload stream and its done event (LanePool) */
    void *staging_ = nullptr; /* pinned, staging_bytes_ >= frame_bytes_ (HostPool) */
    bool lane_bad_ = false;   /* an upload on the lane may not have completed */
    size_t staging_bytes_ = 0;
    std::string error_;
};

} // namespace

bool reference_release_idle(bool all)
{
    if (!vmaf_device::driver_usable())
        return true;
    const ContextScope scope("idle_push_references");
    if (!scope.pushed()) /* nothing is evicted: a later release retries */
        return false;
    Cache::get().shrink(all ? 0 : Cache::idle_floor());
    return true;
}

std::unique_ptr<ReferenceInput> ReferenceInput::open(const char *path, unsigned width,
                                                     unsigned height, VmafxDevice *device,
                                                     std::string *why)
{
    auto input = std::make_unique<ReferenceInputImpl>();
    if (!input->init(path, width, height, device, why))
        return nullptr;
    return input;
}
