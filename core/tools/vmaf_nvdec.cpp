/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * NVDEC distorted input (vmaf_nvdec.h): a bitstream reader, NVIDIA's parser
 * and decoder (Video Codec SDK, loaded from the driver at run time), a
 * process-wide pool of device buffers, and the VMAFx device import.
 *
 * Every picture is in device memory from decode to score: the decoder's
 * output surface is copied on the device into a pool buffer (the surface goes
 * back to the decoder at once; NVDEC has only a few) and imported as NV12.
 * A buffer goes back to the pool (vmaf_device_pool.h) when VMAFx drops the
 * frame's last reference.
 */
#include "vmaf_nvdec.h"

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <condition_variable>
#include <cstring>
#include <deque>
#include <fstream>
#include <map>
#include <mutex>
#include <sstream>
#include <thread>
#include <tuple>
#include <vector>

#include "vmaf_device_pool.h"

namespace
{

using vmaf_device::align_up;
using vmaf_device::Buffer;
using vmaf_device::ContextScope;
using vmaf_device::driver;
using vmaf_device::kPitchAlign;
using vmaf_device::Lane;
using vmaf_device::LanePool;
using vmaf_device::Pool;

/* Annex B input is fed to the parser in pieces of this size. */
constexpr size_t kAnnexBChunk = 256 * 1024;
/* Pictures the parser may hold back before display (NVIDIA recommends 2-4:
 * lets decode run ahead of the copies). */
constexpr unsigned kDisplayDelay = 2;
/* Decode surfaces beyond the stream's minimum, for that delay. */
constexpr unsigned kExtraDecodeSurfaces = 4;
/* Decode surfaces a session gets at least, so that streams of one codec and size
 * share pooled sessions (DecoderPool keys on the count): the stream's minimum
 * varies with its reference structure, and a key per minimum missed the pool on
 * 73 % of runs (2026-12-11). More surfaces than needed change no picture. NVDEC
 * takes at most 32. */
constexpr unsigned kPooledDecodeSurfaces = 20;
constexpr unsigned kMaxDecodeSurfaces = 32;
/* Decoded pictures the decode thread may hold ahead of the scorer: enough to
 * hide a copy's wait, few enough to bound a run's device memory. */
constexpr size_t kDecodeAhead = 4;
constexpr size_t kIvfHeader = 32;
constexpr size_t kIvfFrameHeader = 12;

/* Reads the whole stream and yields the parser's packets: an IVF frame each,
 * or Annex B in fixed pieces. */
class PacketReader
{
  public:
    bool open(const char *path, bool ivf, std::string *why)
    {
        std::ifstream in(path, std::ios::binary);
        if (!in) {
            *why = std::string("cannot open ") + path;
            return false;
        }
        data_.assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
        ivf_ = ivf;
        if (ivf && (data_.size() < kIvfHeader || std::memcmp(data_.data(), "DKIF", 4) != 0)) {
            *why = std::string(path) + " is not IVF";
            return false;
        }
        pos_ = ivf ? kIvfHeader : 0;
        return true;
    }

    /* The next packet; false at the end of the data. */
    bool next(const uint8_t **payload, size_t *size)
    {
        if (ivf_) {
            if (pos_ + kIvfFrameHeader > data_.size())
                return false;
            uint32_t n = 0;
            std::memcpy(&n, &data_[pos_], 4); /* little-endian hosts only */
            pos_ += kIvfFrameHeader;
            n = static_cast<uint32_t>(std::min<size_t>(n, data_.size() - pos_));
            *payload = &data_[pos_];
            *size = n;
            pos_ += n;
            return true;
        }
        if (pos_ >= data_.size())
            return false;
        *payload = &data_[pos_];
        *size = std::min(kAnnexBChunk, data_.size() - pos_);
        pos_ += *size;
        return true;
    }

  private:
    std::vector<uint8_t> data_;
    size_t pos_ = 0;
    bool ivf_ = false;
};

struct Codec {
    const char *name;
    cudaVideoCodec id;
    bool ivf;
};

constexpr Codec kCodecs[] = {
    {"h264", cudaVideoCodec_H264, false},
    {"hevc", cudaVideoCodec_HEVC, false},
    {"av1", cudaVideoCodec_AV1, true},
    {"vp9", cudaVideoCodec_VP9, true},
};

/* Everything a decoder session was created with. A pooled session serves only
 * a stream whose create configuration equals it in every field, crop and
 * surface counts included: NVDEC sizes its surfaces and output from them. */
struct DecoderKey {
    CUcontext ctx;
    int codec, chroma, output, deinterlace, bit_depth_minus8;
    unsigned long flags, surfaces, output_surfaces, width, height, max_width, max_height,
        target_width, target_height;
    short left, top, right, bottom;

    static DecoderKey of(const CUVIDDECODECREATEINFO &ci)
    {
        return {driver().ctx,
                ci.CodecType,
                ci.ChromaFormat,
                ci.OutputFormat,
                ci.DeinterlaceMode,
                static_cast<int>(ci.bitDepthMinus8),
                ci.ulCreationFlags,
                ci.ulNumDecodeSurfaces,
                ci.ulNumOutputSurfaces,
                ci.ulWidth,
                ci.ulHeight,
                ci.ulMaxWidth,
                ci.ulMaxHeight,
                ci.ulTargetWidth,
                ci.ulTargetHeight,
                ci.display_area.left,
                ci.display_area.top,
                ci.display_area.right,
                ci.display_area.bottom};
    }

    auto tie() const
    {
        return std::tie(ctx, codec, chroma, output, deinterlace, bit_depth_minus8, flags, surfaces,
                        output_surfaces, width, height, max_width, max_height, target_width,
                        target_height, left, top, right, bottom);
    }
    bool operator<(const DecoderKey &o) const { return tie() < o.tie(); }
};

/* Decoder sessions a `--serve` process keeps between runs
 * (VMAFX_REUSE_DECODERS). Creating and destroying a session per stream took
 * 59 and 52 ms of driver calls, and while one was in progress the other runs
 * of the server mostly stopped feeding the GPU (2026-12-11 traces: 86-89 % of
 * GPU-idle time). A session is leased to one input at a time; it comes back
 * only from a run that ended without a decode or copy failure, after the
 * input has drained its parser, mappings, queued pictures and copies. */
class DecoderPool
{
  public:
    static DecoderPool &get()
    {
        static DecoderPool pool;
        return pool;
    }

    /* An idle session of exactly `key`, now leased to the caller; nullptr if none. */
    CUvideodecoder take(const DecoderKey &key)
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        auto it = idle_.find(key);
        if (it == idle_.end())
            return nullptr;
        const CUvideodecoder d = it->second.decoder;
        idle_.erase(it);
        leased_++;
        high_water_ = std::max(high_water_, leased_ + idle_.size());
        return d;
    }

    /* A session the caller created; counted as leased. */
    void created()
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        leased_++;
        high_water_ = std::max(high_water_, leased_ + idle_.size());
    }

    /* The lease ends: kept idle when `clean` and reuse is on, else destroyed;
     * the oldest idle sessions past kMaxIdle are destroyed (the primary
     * context must be current). */
    void give_back(const DecoderKey &key, CUvideodecoder d, bool clean)
    {
        std::vector<CUvideodecoder> doomed;
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            leased_--;
            if (clean && vmaf_device::reuse_enabled("VMAFX_REUSE_DECODERS")) {
                idle_.emplace(key, Idle{d, ++clock_});
                while (idle_.size() > kMaxIdle) {
                    auto oldest = idle_.begin();
                    for (auto it = idle_.begin(); it != idle_.end(); ++it)
                        if (it->second.returned < oldest->second.returned)
                            oldest = it;
                    doomed.push_back(oldest->second.decoder);
                    idle_.erase(oldest);
                }
            } else {
                doomed.push_back(d);
            }
        }
        for (CUvideodecoder x : doomed)
            driver().cuvid->cuvidDestroyDecoder(x);
    }

    /* Destroy every idle session (an idle server, vmaf_serve.cpp). */
    /* The number confirmed destroyed (a failed destroy is withheld, not
     * retried: the handle's state is unknown), or -1 when the context push
     * failed (the sessions then stay in the pool for a later release). */
    long release_idle()
    {
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            if (idle_.empty())
                return 0;
        }
        const ContextScope scope("idle_push_decoders");
        if (!scope.pushed())
            return -1;
        std::vector<CUvideodecoder> doomed;
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            for (auto &kv : idle_)
                doomed.push_back(kv.second.decoder);
            idle_.clear();
        }
        long destroyed = 0;
        for (CUvideodecoder d : doomed) {
            const CUresult res = vmaf_device::inject_fault("decoder_destroy") ?
                                     CUDA_ERROR_UNKNOWN :
                                     driver().cuvid->cuvidDestroyDecoder(d);
            if (res == CUDA_SUCCESS)
                destroyed++;
            else /* its release is not confirmed: never reused, counted as withheld */
                vmaf_device::withhold("an idle NVDEC decoder session (its destroy failed)");
        }
        return destroyed;
    }

    std::string report()
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return std::to_string(idle_.size()) + " idle decoders, " + std::to_string(leased_) +
               " leased, " + std::to_string(high_water_) + " at most";
    }

  private:
    /* Idle sessions kept at most: a pass is ordered by clip, so a few sizes are
     * live at once (2026-12-11: 32 at 1080p held about 2 GB of the card). */
    static constexpr size_t kMaxIdle = 12;
    struct Idle {
        CUvideodecoder decoder;
        uint64_t returned; /* clock_ when it came back: the oldest goes first */
    };
    std::mutex mutex_;
    std::multimap<DecoderKey, Idle> idle_;
    size_t leased_ = 0;
    size_t high_water_ = 0;
    uint64_t clock_ = 0;
};

class NvdecInputImpl final : public NvdecInput
{
  public:
    ~NvdecInputImpl() override
    {
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            stop_ = true;
        }
        changed_.notify_all();
        if (worker_.joinable())
            worker_.join();
        /* The decode thread has stopped: no parser callback runs any more, and
         * every mapping it made is unmapped (copy_out). */
        const ContextScope scope;
        if (current_)
            vmafx_frame_unref(current_);
        for (Buffer *b : decoded_)
            Pool::get().give_back(b); /* each one's copy completed (copy_out) */
        /* A resource goes back only when its teardown is known to have
         * succeeded: the parser destroyed, every copy on the lane complete. */
        const bool parser_gone =
            !parser_ || (!vmaf_device::inject_fault("nvdec_parser_destroy") &&
                         driver().cuvid->cuvidDestroyVideoParser(parser_) == CUDA_SUCCESS);
        const bool lane_idle =
            !lane_bad_ && (!lane_.stream || (!vmaf_device::inject_fault("nvdec_lane_sync") &&
                                             driver().cu->cuStreamSynchronize(lane_.stream) ==
                                                 CUDA_SUCCESS));
        /* A session is reused only after a clean run that submitted the end of
         * the stream: the parser then flushed and displayed every decoded
         * picture, and each display's copy completed, so no decode of this run
         * is still in flight. A failed, cancelled or frame-limited run's session
         * is destroyed. */
        if (decoder_ && lane_bad_) /* a copy may still read a mapped surface of it */
            vmaf_device::withhold("an NVDEC decoder session (a mapped surface may still be read)");
        else if (decoder_)
            DecoderPool::get().give_back(key_, decoder_,
                                         !failed_ && eos_done_ && parser_gone && lane_idle);
        if (lane_idle)
            LanePool::get().give_back(lane_);
        else if (lane_.stream)
            vmaf_device::withhold("an NVDEC copy lane");
        if (std::getenv("VMAFX_REPORT_FENCES"))
            std::fprintf(stderr, "vmaf nvdec: %s, %zu idle lanes\n",
                         DecoderPool::get().report().c_str(), LanePool::get().idle());
        if (device_)
            vmafx_device_unref(device_);
        if (dump_)
            std::fclose(dump_);
    }

    bool init(const NvdecInputConfig &config, std::string *why)
    {
        const Codec *codec = nullptr;
        for (const Codec &c : kCodecs)
            if (std::strcmp(c.name, config.codec) == 0)
                codec = &c;
        if (!codec) {
            *why = std::string("NVDEC: unsupported codec ") + config.codec;
            unsupported_ = true;
            return false;
        }
        if (config.width % 2 || config.height % 2) {
            *why = "NVDEC: odd picture size";
            unsupported_ = true;
            return false;
        }
        width_ = config.width;
        height_ = config.height;
        if (!driver().error.empty()) {
            *why = "NVDEC: " + driver().error;
            return false;
        }
        if (!reader_.open(config.path, codec->ivf, why))
            return false;
        if (config.slots_path && !read_slots(config.slots_path, why))
            return false;
        VmafxDeviceDesc desc = VMAFX_DEVICE_DESC_INIT;
        desc.backend = VMAFX_BACKEND_CUDA;
        desc.index = 0;
        VmafxError *err = nullptr;
        if (vmafx_device_create(&desc, &device_, &err) != VMAFX_OK) {
            *why = std::string("NVDEC: no VMAFx CUDA device: ") + vmafx_error_message(err);
            vmafx_error_free(err);
            return false;
        }
        const ContextScope scope;
        if (!LanePool::get().acquire(&lane_)) {
            *why = "NVDEC: cannot create a stream";
            return false;
        }
        CUVIDPARSERPARAMS params = {};
        params.CodecType = codec->id;
        params.ulMaxNumDecodeSurfaces = 1; /* raised by the sequence callback */
        params.ulMaxDisplayDelay = kDisplayDelay;
        params.pUserData = this;
        params.pfnSequenceCallback = on_sequence;
        params.pfnDecodePicture = on_decode;
        params.pfnDisplayPicture = on_display;
        params.pfnGetOperatingPoint = on_operating_point;
        if (driver().cuvid->cuvidCreateVideoParser(&parser_, &params) != CUDA_SUCCESS) {
            *why = "NVDEC: cannot create the parser";
            return false;
        }
        if (const char *dump = std::getenv("VMAFX_NVDEC_DUMP"))
            dump_ = std::fopen(dump, "wb");
        worker_ = std::thread([this] { decode_all(); });
        return true;
    }

    int next_distorted(VmafPicture *pic) override
    {
        const uint64_t slot = shown_++;
        if (slots_.empty()) {
            if (!advance())
                return failed() ? -1 : 1;
        } else {
            if (!current_ && !advance())
                return -1;
            while (next_picture_ < slots_.size() && slots_[next_picture_] <= slot)
                if (!advance())
                    return -1;
        }
        VmafxError *err = nullptr;
        if (vmafx_frame_to_picture(current_, pic, &err) != VMAFX_OK)
            return fail_vmafx("picture", err);
        return 0;
    }

    VmafxDevice *device() const override { return device_; }
    /* Snapshots under the lock: the decode thread may still be writing them
     * when another input's failure ends the run. */
    std::string error() const override
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return error_;
    }
    bool unsupported() const override
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return unsupported_;
    }

  private:
    bool read_slots(const char *path, std::string *why)
    {
        std::ifstream in(path);
        if (!in) {
            *why = std::string("cannot open ") + path;
            return false;
        }
        uint64_t v = 0;
        while (in >> v) {
            if (!slots_.empty() && v < slots_.back()) {
                *why = std::string(path) + ": slots must not decrease";
                return false;
            }
            slots_.push_back(v);
        }
        if (slots_.empty() || slots_.front() != 0) {
            *why = std::string(path) + ": the first picture must fill slot 0";
            return false;
        }
        return true;
    }

    /* The decode thread: feeds the parser (whose display callback queues each
     * picture, waiting while kDecodeAhead are queued) until the end, an error
     * or the run's end. */
    void decode_all()
    {
        const ContextScope scope;
        bool more = true;
        while (more && !failed() && !stopping()) {
            CUVIDSOURCEDATAPACKET pkt = {};
            const uint8_t *payload = nullptr;
            size_t size = 0;
            if (reader_.next(&payload, &size)) {
                pkt.payload = payload;
                pkt.payload_size = static_cast<unsigned long>(size);
            } else {
                pkt.flags = CUVID_PKT_ENDOFSTREAM;
                more = false;
            }
            if (driver().cuvid->cuvidParseVideoData(parser_, &pkt) != CUDA_SUCCESS) {
                fail("the parser refused the stream");
            } else if (!more) {
                const std::lock_guard<std::mutex> lock(mutex_);
                eos_done_ = true;
            }
        }
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            ended_ = true;
        }
        changed_.notify_all();
    }

    /* Make the next decoded picture current; false at the end or on error. */
    bool advance()
    {
        Buffer *b = nullptr;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            changed_.wait(lock, [this] { return !decoded_.empty() || ended_; });
            if (!decoded_.empty()) {
                b = decoded_.front();
                decoded_.pop_front();
            }
        }
        changed_.notify_all();
        if (!b) {
            if (!failed() && !slots_.empty())
                fail("the stream has fewer pictures than --distorted-slots");
            return false;
        }
        VmafxFrame *frame = import(b);
        if (!frame)
            return false;
        if (current_)
            vmafx_frame_unref(current_);
        current_ = frame;
        next_picture_++;
        return true;
    }

    /* A frame over pool buffer `b`; the buffer returns to the pool with the
     * frame's last reference (its release event recorded in `b->fence`). */
    VmafxFrame *import(Buffer *b)
    {
        const size_t pitch = align_up(width_, kPitchAlign);
        const vmaf_device::PlaneLayout layout[3] = {{0, pitch}, {pitch * height_, pitch}, {0, 0}};
        std::string why;
        bool in_use = false;
        VmafxFrame *frame = vmaf_device::import_buffer(device_, b, VMAFX_PIXEL_FORMAT_NV12, width_,
                                                       height_, 2, layout, Pool::released, b,
                                                       &b->fence, &in_use, &why);
        if (!frame) {
            if (in_use) /* the import may still work on it */
                vmaf_device::withhold("an NVDEC picture buffer (imported, no release fence)");
            else
                Pool::get().give_back(b);
            fail(why);
        }
        return frame;
    }

    int fail(const std::string &why)
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        if (!failed_)
            error_ = "NVDEC: " + why;
        failed_ = true;
        return -1;
    }

    bool failed()
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return failed_;
    }

    bool stopping()
    {
        const std::lock_guard<std::mutex> lock(mutex_);
        return stop_;
    }

    int fail_vmafx(const char *what, VmafxError *err)
    {
        fail(std::string(what) + ": " + (err ? vmafx_error_message(err) : "failed"));
        vmafx_error_free(err);
        return -1;
    }

    int refuse(const std::string &why)
    {
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            unsupported_ = true;
        }
        fail(why);
        return 0;
    }

    static int CUDAAPI on_sequence(void *user, CUVIDEOFORMAT *f)
    {
        auto *self = static_cast<NvdecInputImpl *>(user);
        const unsigned w = static_cast<unsigned>(f->display_area.right - f->display_area.left);
        const unsigned h = static_cast<unsigned>(f->display_area.bottom - f->display_area.top);
        if (f->chroma_format != cudaVideoChromaFormat_420 || f->bit_depth_luma_minus8 ||
            f->bit_depth_chroma_minus8)
            return self->refuse("not 8-bit 4:2:0");
        if (w != self->width_ || h != self->height_)
            return self->refuse("coded at " + std::to_string(w) + "x" + std::to_string(h) +
                                ", shown at " + std::to_string(self->width_) + "x" +
                                std::to_string(self->height_));
        const unsigned surfaces =
            std::min(kMaxDecodeSurfaces, std::max(kPooledDecodeSurfaces,
                                                  f->min_num_decode_surfaces + kExtraDecodeSurfaces));
        CUVIDDECODECREATEINFO ci = {};
        ci.CodecType = f->codec;
        ci.ChromaFormat = f->chroma_format;
        ci.OutputFormat = cudaVideoSurfaceFormat_NV12;
        ci.DeinterlaceMode = cudaVideoDeinterlaceMode_Weave;
        ci.ulCreationFlags = cudaVideoCreate_PreferCUVID;
        ci.ulNumDecodeSurfaces = surfaces;
        ci.ulNumOutputSurfaces = 2;
        ci.ulWidth = ci.ulMaxWidth = f->coded_width;
        ci.ulHeight = ci.ulMaxHeight = f->coded_height;
        ci.display_area.left = static_cast<short>(f->display_area.left);
        ci.display_area.top = static_cast<short>(f->display_area.top);
        ci.display_area.right = static_cast<short>(f->display_area.right);
        ci.display_area.bottom = static_cast<short>(f->display_area.bottom);
        ci.ulTargetWidth = w;
        ci.ulTargetHeight = h;
        if (self->decoder_) {
            /* A later sequence header must need exactly the session it has: a moved
             * crop at the same sizes changes which pixels are scored, and more
             * surfaces than were allocated cannot be promised to the parser. */
            const DecoderKey key = DecoderKey::of(ci);
            if (!(key < self->key_) && !(self->key_ < key))
                return static_cast<int>(surfaces);
            return self->refuse("the stream's format changes mid-stream");
        }
        self->key_ = DecoderKey::of(ci);
        self->decoder_ = DecoderPool::get().take(self->key_);
        if (!self->decoder_) {
            if (driver().cuvid->cuvidCreateDecoder(&self->decoder_, &ci) != CUDA_SUCCESS) {
                self->decoder_ = nullptr;
                return self->refuse("the decoder refused the format");
            }
            DecoderPool::get().created();
        }
        return static_cast<int>(surfaces);
    }

    static int CUDAAPI on_decode(void *user, CUVIDPICPARAMS *p)
    {
        auto *self = static_cast<NvdecInputImpl *>(user);
        if (!self->decoder_ || driver().cuvid->cuvidDecodePicture(self->decoder_, p) != CUDA_SUCCESS)
            return self->refuse("decode error"), 0;
        return 1;
    }

    static int CUDAAPI on_operating_point(void *, CUVIDOPERATINGPOINTINFO *)
    {
        return 0; /* operating point 0, its highest layer: every shown frame */
    }

    static int CUDAAPI on_display(void *user, CUVIDPARSERDISPINFO *d)
    {
        auto *self = static_cast<NvdecInputImpl *>(user);
        return d ? self->copy_out(d) : 1;
    }

    /* Copy a decoded surface into a pool buffer (NV12, kPitchAlign rows). */
    int copy_out(CUVIDPARSERDISPINFO *d)
    {
        if (failed())
            return 0;
        CUVIDPROCPARAMS pp = {};
        pp.progressive_frame = d->progressive_frame;
        pp.top_field_first = d->top_field_first;
        pp.second_field = d->repeat_first_field + 1;
        pp.unpaired_field = d->repeat_first_field < 0;
        pp.output_stream = lane_.stream;
        CUVIDGETDECODESTATUS status = {};
        if (driver().cuvid->cuvidGetDecodeStatus(decoder_, d->picture_index, &status) ==
                CUDA_SUCCESS &&
            (status.decodeStatus == cuvidDecodeStatus_Error ||
             status.decodeStatus == cuvidDecodeStatus_Error_Concealed))
            return refuse("decode error at decode surface " + std::to_string(d->picture_index)), 0;
        CUdeviceptr src = 0;
        unsigned int src_pitch = 0;
        if (driver().cuvid->cuvidMapVideoFrame(decoder_, d->picture_index, &src, &src_pitch, &pp) !=
            CUDA_SUCCESS)
            return fail("cannot map a decoded picture"), 0;
        const size_t pitch = align_up(width_, kPitchAlign);
        Buffer *b = Pool::get().acquire(pitch * height_ * 3 / 2, lane_.stream);
        CUresult res = b ? CUDA_SUCCESS : static_cast<CUresult>(1); /* no buffer */
        if (b) {
            CUDA_MEMCPY2D m = {};
            m.srcMemoryType = CU_MEMORYTYPE_DEVICE;
            m.srcDevice = src;
            m.srcPitch = src_pitch;
            m.dstMemoryType = CU_MEMORYTYPE_DEVICE;
            m.dstDevice = b->ptr;
            m.dstPitch = pitch;
            m.WidthInBytes = width_;
            m.Height = height_;
            res = vmaf_device::inject_fault("nvdec_luma_copy") ?
                      static_cast<CUresult>(1) :
                      driver().cu->cuMemcpy2DAsync(&m, lane_.stream);
            /* the chroma rows follow the luma's in the surface (ulTargetHeight rows) */
            m.srcDevice = src + static_cast<CUdeviceptr>(src_pitch) * height_;
            m.dstDevice = b->ptr + pitch * height_;
            m.Height = height_ / 2;
            if (res == CUDA_SUCCESS)
                res = vmaf_device::inject_fault("nvdec_chroma_copy") ?
                          static_cast<CUresult>(1) :
                          driver().cu->cuMemcpy2DAsync(&m, lane_.stream);
            /* a blocking wait: the thread sleeps instead of spinning */
            res = res == CUDA_SUCCESS ? driver().cu->cuEventRecord(lane_.done, lane_.stream) : res;
            if (res == CUDA_SUCCESS)
                res = vmaf_device::inject_fault("nvdec_sync") ?
                          static_cast<CUresult>(1) :
                          driver().cu->cuEventSynchronize(lane_.done);
        }
        /* After a failure, the lane must be drained before the surface is
         * unmapped or the buffer reused: copies already queued may still run,
         * and even with none queued the lane holds the wait for the buffer's
         * last reader (Pool::acquire), which no other lane would see. */
        const bool settled =
            res == CUDA_SUCCESS || !b ||
            (!vmaf_device::inject_fault("nvdec_drain") &&
             driver().cu->cuStreamSynchronize(lane_.stream) == CUDA_SUCCESS);
        if (!settled) {
            /* A copy may still read the surface and write the buffer: neither the
             * mapping, the buffer, the lane nor the session goes back. */
            vmaf_device::withhold("an NVDEC picture buffer and its mapping");
            lane_bad_ = true;
            return fail("cannot copy a decoded picture, and its copy did not complete"), 0;
        }
        const CUresult unmapped = vmaf_device::inject_fault("nvdec_unmap") ?
                                      static_cast<CUresult>(1) :
                                      driver().cuvid->cuvidUnmapVideoFrame(decoder_, src);
        if (res != CUDA_SUCCESS || unmapped != CUDA_SUCCESS) {
            if (b)
                Pool::get().give_back(b); /* its copies are complete, or none was queued */
            return fail(res != CUDA_SUCCESS ? "cannot copy a decoded picture" :
                                              "cannot unmap a decoded picture"),
                   0;
        }
        if (dump_)
            dump(b, pitch);
        {
            std::unique_lock<std::mutex> lock(mutex_);
            changed_.wait(lock, [this] { return decoded_.size() < kDecodeAhead || stop_; });
            decoded_.push_back(b);
        }
        changed_.notify_all();
        return 1;
    }

    /* VMAFX_NVDEC_DUMP: each decoded picture as planar 4:2:0 on the host, for
     * frame-hash checks against other decoders (tests only). */
    void dump(const Buffer *b, size_t pitch)
    {
        std::vector<uint8_t> nv12(pitch * height_ * 3 / 2);
        driver().cu->cuMemcpyDtoH(nv12.data(), b->ptr, nv12.size());
        for (unsigned y = 0; y < height_; y++)
            std::fwrite(&nv12[y * pitch], 1, width_, dump_);
        std::vector<uint8_t> row(width_ / 2);
        for (unsigned plane = 0; plane < 2; plane++) {
            for (unsigned y = 0; y < height_ / 2; y++) {
                const uint8_t *src = &nv12[(height_ + y) * pitch];
                for (unsigned x = 0; x < width_ / 2; x++)
                    row[x] = src[2 * x + plane];
                std::fwrite(row.data(), 1, row.size(), dump_);
            }
        }
    }

    PacketReader reader_;
    std::vector<uint64_t> slots_;
    unsigned width_ = 0, height_ = 0;
    VmafxDevice *device_ = nullptr;
    Lane lane_; /* the decode thread's copy stream and its done event (LanePool) */
    CUvideoparser parser_ = nullptr;
    CUvideodecoder decoder_ = nullptr; /* leased from DecoderPool, created as key_ */
    DecoderKey key_ = {};
    bool eos_done_ = false; /* the parser took the end of the stream (guarded by mutex_) */
    bool lane_bad_ = false; /* decode thread: a copy on the lane may not have completed */
    std::thread worker_;
    mutable std::mutex mutex_; /* guards decoded_, ended_, stop_, failed_, error_, unsupported_, eos_done_ */
    std::condition_variable changed_;
    std::deque<Buffer *> decoded_;
    bool ended_ = false, stop_ = false, failed_ = false;
    std::string error_;
    bool unsupported_ = false;      /* guarded by mutex_ */
    VmafxFrame *current_ = nullptr; /* scoring thread: the picture shown now */
    size_t next_picture_ = 0;       /* decoded pictures made current so far */
    uint64_t shown_ = 0;
    FILE *dump_ = nullptr; /* decode thread */
};

} // namespace

long nvdec_release_idle()
{
    return vmaf_device::driver_usable() ? DecoderPool::get().release_idle() : 0;
}

std::unique_ptr<NvdecInput> NvdecInput::open(const NvdecInputConfig &config, std::string *why,
                                             bool *unsupported)
{
    auto input = std::make_unique<NvdecInputImpl>();
    if (!input->init(config, why)) {
        *unsupported = input->unsupported();
        return nullptr;
    }
    return input;
}
