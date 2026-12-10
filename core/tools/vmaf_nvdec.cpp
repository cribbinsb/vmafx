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
 * The reference's host picture is uploaded into a pool buffer and imported as
 * planar 4:2:0, since libvmaf scores a pair only from one kind of memory.
 * A buffer goes back to the pool when VMAFx drops the frame's last reference;
 * its next writer waits on the device for the frame's release event first.
 */
#include "vmaf_nvdec.h"

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fstream>
#include <map>
#include <mutex>
#include <sstream>
#include <vector>

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunused-parameter"
#include <ffnvcodec/dynlink_loader.h>
#pragma GCC diagnostic pop

#include "vmafx/vmafx.h"
#include "vmafx/libvmaf_bridge.h"

namespace
{

/* Row pitch of every pool buffer plane: the extractors bind planes whose rows
 * are 8-byte aligned (import_frame.c); 256 matches cuMemAlloc's alignment. */
constexpr size_t kPitchAlign = 256;
/* Idle pool buffers kept for the next run; past this they are freed. */
constexpr size_t kPoolIdleBytes = size_t{1} << 30;
/* Annex B input is fed to the parser in pieces of this size. */
constexpr size_t kAnnexBChunk = 256 * 1024;
/* Pictures the parser may hold back before display (NVIDIA recommends 2-4:
 * lets decode run ahead of the copies). */
constexpr unsigned kDisplayDelay = 2;
/* Decode surfaces beyond the stream's minimum, for that delay. */
constexpr unsigned kExtraDecodeSurfaces = 4;
constexpr size_t kIvfHeader = 32;
constexpr size_t kIvfFrameHeader = 12;

size_t align_up(size_t v, size_t a) { return (v + a - 1) / a * a; }

/* The driver's CUDA and NVDEC entry points, loaded once per process. */
struct Driver {
    CudaFunctions *cu = nullptr;
    CuvidFunctions *cuvid = nullptr;
    CUcontext ctx = nullptr; /* device 0's primary context, as libvmaf's */
    std::string error;
};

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

/* The primary context current on this thread for the object's lifetime. */
class ContextScope
{
  public:
    ContextScope() { driver().cu->cuCtxPushCurrent(driver().ctx); }
    ~ContextScope()
    {
        CUcontext popped = nullptr;
        driver().cu->cuCtxPopCurrent(&popped);
    }
    ContextScope(const ContextScope &) = delete;
    ContextScope &operator=(const ContextScope &) = delete;
};

/* One device allocation of the pool. `fence` is the release event of the
 * frame that last read it; the next writer's stream waits on it. */
struct Buffer {
    CUdeviceptr ptr = 0;
    size_t bytes = 0;
    VmafxFence fence = VMAFX_FENCE_INIT;
};

/* The process-wide pool (a server keeps its buffers across runs). */
class Pool
{
  public:
    static Pool &get()
    {
        static Pool pool;
        return pool;
    }

    /* A buffer of `bytes`, writable on `stream` (which waits for its last
     * reader). nullptr when the device has no memory. */
    Buffer *acquire(size_t bytes, CUstream stream)
    {
        Buffer *b = nullptr;
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            auto &list = free_[bytes];
            if (!list.empty()) {
                b = list.back();
                list.pop_back();
                idle_ -= bytes;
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

    /* VMAFx's release callback: the frame's last reference is gone. */
    static void released(void *user) { get().give_back(static_cast<Buffer *>(user)); }

    void give_back(Buffer *b)
    {
        {
            const std::lock_guard<std::mutex> lock(mutex_);
            if (idle_ + b->bytes <= kPoolIdleBytes) {
                free_[b->bytes].push_back(b);
                idle_ += b->bytes;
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

  private:
    std::mutex mutex_;
    std::map<size_t, std::vector<Buffer *>> free_;
    size_t idle_ = 0;
};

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

class NvdecInputImpl final : public NvdecInput
{
  public:
    ~NvdecInputImpl() override
    {
        const ContextScope scope;
        if (current_)
            vmafx_frame_unref(current_);
        for (Buffer *b : decoded_)
            Pool::get().give_back(b);
        if (parser_)
            driver().cuvid->cuvidDestroyVideoParser(parser_);
        if (decoder_)
            driver().cuvid->cuvidDestroyDecoder(decoder_);
        if (stream_)
            driver().cu->cuStreamDestroy(stream_);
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
        if (driver().cu->cuStreamCreate(&stream_, CU_STREAM_NON_BLOCKING) != CUDA_SUCCESS) {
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
        return true;
    }

    int next_distorted(VmafPicture *pic) override
    {
        const uint64_t slot = shown_++;
        if (slots_.empty()) {
            if (!advance())
                return failed_ ? -1 : 1;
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

    int upload_reference(VmafPicture *pic) override
    {
        const ContextScope scope;
        const size_t pitch_y = align_up(pic->w[0], kPitchAlign);
        const size_t pitch_c = align_up(pic->w[1], kPitchAlign);
        const size_t bytes = pitch_y * pic->h[0] + 2 * pitch_c * pic->h[1];
        Buffer *b = Pool::get().acquire(bytes, stream_);
        if (!b)
            return fail("no device memory for a reference picture");
        const size_t pitch[3] = {pitch_y, pitch_c, pitch_c};
        const size_t offset[3] = {0, pitch_y * pic->h[0], pitch_y * pic->h[0] + pitch_c * pic->h[1]};
        for (unsigned i = 0; i < 3; i++) {
            CUDA_MEMCPY2D m = {};
            m.srcMemoryType = CU_MEMORYTYPE_HOST;
            m.srcHost = pic->data[i];
            m.srcPitch = static_cast<size_t>(pic->stride[i]);
            m.dstMemoryType = CU_MEMORYTYPE_DEVICE;
            m.dstDevice = b->ptr + offset[i];
            m.dstPitch = pitch[i];
            m.WidthInBytes = pic->w[i];
            m.Height = pic->h[i];
            if (driver().cu->cuMemcpy2DAsync(&m, stream_) != CUDA_SUCCESS) {
                Pool::get().give_back(b);
                return fail("reference upload failed");
            }
        }
        const unsigned w = pic->w[0];
        const unsigned h = pic->h[0];
        driver().cu->cuStreamSynchronize(stream_);
        (void)vmaf_picture_unref(pic);
        VmafxFrame *frame = import(b, VMAFX_PIXEL_FORMAT_YUV420P, w, h, 3, pitch, offset);
        if (!frame)
            return -1;
        VmafxError *err = nullptr;
        const VmafxStatus status = vmafx_frame_to_picture(frame, pic, &err);
        vmafx_frame_unref(frame);
        return status == VMAFX_OK ? 0 : fail_vmafx("reference picture", err);
    }

    VmafxDevice *device() const override { return device_; }
    const std::string &error() const override { return error_; }
    bool unsupported() const override { return unsupported_; }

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

    /* Make the next decoded picture current; false at the end or on error. */
    bool advance()
    {
        const ContextScope scope;
        while (decoded_.empty() && !failed_ && !ended_) {
            CUVIDSOURCEDATAPACKET pkt = {};
            const uint8_t *payload = nullptr;
            size_t size = 0;
            if (reader_.next(&payload, &size)) {
                pkt.payload = payload;
                pkt.payload_size = static_cast<unsigned long>(size);
            } else {
                pkt.flags = CUVID_PKT_ENDOFSTREAM;
                ended_ = true;
            }
            if (driver().cuvid->cuvidParseVideoData(parser_, &pkt) != CUDA_SUCCESS && !failed_)
                fail("the parser refused the stream");
        }
        if (decoded_.empty()) {
            if (!failed_ && !slots_.empty())
                fail("the stream has fewer pictures than --distorted-slots");
            return false;
        }
        Buffer *b = decoded_.front();
        decoded_.pop_front();
        const size_t pitch[3] = {align_up(width_, kPitchAlign), align_up(width_, kPitchAlign), 0};
        const size_t offset[3] = {0, pitch[0] * height_, 0};
        VmafxFrame *frame = import(b, VMAFX_PIXEL_FORMAT_NV12, width_, height_, 2, pitch, offset);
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
    VmafxFrame *import(Buffer *b, uint32_t pix_fmt, unsigned w, unsigned h, uint32_t planes,
                       const size_t pitch[3], const size_t offset[3])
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
            d.plane[i].offset = offset[i];
            d.plane[i].pitch = pitch[i];
            d.plane[i].size = b->bytes;
        }
        d.release = Pool::released;
        d.user = b;
        VmafxFrame *frame = nullptr;
        VmafxError *err = nullptr;
        if (vmafx_frame_import(device_, &d, &frame, &err) != VMAFX_OK) {
            Pool::get().give_back(b);
            fail_vmafx("import", err);
            return nullptr;
        }
        if (vmafx_frame_release_fence(frame, VMAFX_FENCE_CUDA_EVENT, &b->fence, &err) != VMAFX_OK) {
            vmafx_frame_unref(frame);
            fail_vmafx("release fence", err);
            return nullptr;
        }
        return frame;
    }

    int fail(const std::string &why)
    {
        if (!failed_)
            error_ = "NVDEC: " + why;
        failed_ = true;
        return -1;
    }

    int fail_vmafx(const char *what, VmafxError *err)
    {
        fail(std::string(what) + ": " + (err ? vmafx_error_message(err) : "failed"));
        vmafx_error_free(err);
        return -1;
    }

    int refuse(const std::string &why)
    {
        unsupported_ = true;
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
        const unsigned surfaces = f->min_num_decode_surfaces + kExtraDecodeSurfaces;
        if (self->decoder_) {
            if (f->coded_width == self->coded_w_ && f->coded_height == self->coded_h_)
                return static_cast<int>(surfaces);
            return self->refuse("the coded size changes");
        }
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
        if (driver().cuvid->cuvidCreateDecoder(&self->decoder_, &ci) != CUDA_SUCCESS) {
            self->decoder_ = nullptr;
            return self->refuse("the decoder refused the format");
        }
        self->coded_w_ = f->coded_width;
        self->coded_h_ = f->coded_height;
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
        if (failed_)
            return 0;
        CUVIDPROCPARAMS pp = {};
        pp.progressive_frame = d->progressive_frame;
        pp.top_field_first = d->top_field_first;
        pp.second_field = d->repeat_first_field + 1;
        pp.unpaired_field = d->repeat_first_field < 0;
        pp.output_stream = stream_;
        CUVIDGETDECODESTATUS status = {};
        if (driver().cuvid->cuvidGetDecodeStatus(decoder_, d->picture_index, &status) ==
                CUDA_SUCCESS &&
            (status.decodeStatus == cuvidDecodeStatus_Error ||
             status.decodeStatus == cuvidDecodeStatus_Error_Concealed))
            return refuse("decode error at picture " + std::to_string(next_picture_)), 0;
        CUdeviceptr src = 0;
        unsigned int src_pitch = 0;
        if (driver().cuvid->cuvidMapVideoFrame(decoder_, d->picture_index, &src, &src_pitch, &pp) !=
            CUDA_SUCCESS)
            return fail("cannot map a decoded picture"), 0;
        const size_t pitch = align_up(width_, kPitchAlign);
        Buffer *b = Pool::get().acquire(pitch * height_ * 3 / 2, stream_);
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
            res = driver().cu->cuMemcpy2DAsync(&m, stream_);
            /* the chroma rows follow the luma's in the surface (ulTargetHeight rows) */
            m.srcDevice = src + static_cast<CUdeviceptr>(src_pitch) * height_;
            m.dstDevice = b->ptr + pitch * height_;
            m.Height = height_ / 2;
            res = res == CUDA_SUCCESS ? driver().cu->cuMemcpy2DAsync(&m, stream_) : res;
            res = res == CUDA_SUCCESS ? driver().cu->cuStreamSynchronize(stream_) : res;
        }
        driver().cuvid->cuvidUnmapVideoFrame(decoder_, src);
        if (res != CUDA_SUCCESS) {
            if (b)
                Pool::get().give_back(b);
            return fail("cannot copy a decoded picture"), 0;
        }
        if (dump_)
            dump(b, pitch);
        decoded_.push_back(b);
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
    unsigned coded_w_ = 0, coded_h_ = 0;
    VmafxDevice *device_ = nullptr;
    CUstream stream_ = nullptr;
    CUvideoparser parser_ = nullptr;
    CUvideodecoder decoder_ = nullptr;
    std::deque<Buffer *> decoded_;
    VmafxFrame *current_ = nullptr; /* the picture shown now */
    size_t next_picture_ = 0;       /* decoded pictures made current so far */
    uint64_t shown_ = 0;
    bool ended_ = false, failed_ = false, unsupported_ = false;
    std::string error_;
    FILE *dump_ = nullptr;
};

} // namespace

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
