/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * Distorted input from a bitstream, decoded by NVDEC into device memory
 * (`vmaf --distorted-codec CODEC -d STREAM`, CUDA backend only).
 *
 * The decoded pictures never leave the card: each NVDEC output surface is
 * copied on the device into a buffer of the process-wide pool and handed to
 * the scorer through the VMAFx device import (an NV12 import: the luma is
 * bound in place, the chroma de-interleaved on the device, no resampling).
 * The reference is still read from its raw file; since libvmaf scores a pair
 * only when both pictures live in the same kind of memory, each reference
 * picture is uploaded into a device buffer of the same pool as well.
 *
 * Codecs: h264 and hevc (Annex B), av1 and vp9 (IVF), 8-bit 4:2:0 at one
 * size throughout. Anything else ends the run with
 * VMAF_EXIT_NVDEC_UNSUPPORTED, so that the caller decodes the stream on the
 * CPU instead.
 *
 * Held pictures: with --distorted-slots, decoded picture k is shown from its
 * slot until the next picture's slot; a held slot re-references the same
 * device picture (no copy).
 */
#ifndef VMAF_NVDEC_H_
#define VMAF_NVDEC_H_

#include <memory>
#include <string>

#include "libvmaf/libvmaf.h"
#include "vmafx/libvmaf_bridge.h"
#include "vmafx/vmafx.h"

/* The run cannot be scored from NVDEC (codec, chroma format, bit depth, size
 * or a decode error): the caller decodes it on the CPU. */
#define VMAF_EXIT_NVDEC_UNSUPPORTED 89

struct NvdecInputConfig {
    const char *codec;      /* h264, hevc, av1, vp9 */
    const char *path;       /* the bitstream */
    const char *slots_path; /* NULL: every decoded picture fills one slot */
    unsigned width;         /* the shown size the reference has */
    unsigned height;
};

class NvdecInput
{
  public:
    /* nullptr and `why` set when the stream or the device cannot be used;
     * `*unsupported` then tells a stream NVDEC cannot take (codec, size). */
    static std::unique_ptr<NvdecInput> open(const NvdecInputConfig &config, std::string *why,
                                            bool *unsupported);
    virtual ~NvdecInput() = default;

    /* The next shown distorted picture, as a device picture: 0, 1 at the end
     * of the slots (or of the stream), -1 on an error (`error()` says which;
     * `unsupported()` tells a stream NVDEC cannot take from a failure). */
    [[nodiscard]] virtual int next_distorted(VmafPicture *pic) = 0;

    /* Replace the host picture `pic` (consumed) by a device copy of it. */
    [[nodiscard]] virtual int upload_reference(VmafPicture *pic) = 0;

    /* The device the pictures live on: the context must score on it. */
    [[nodiscard]] virtual VmafxDevice *device() const = 0;

    [[nodiscard]] virtual const std::string &error() const = 0;
    [[nodiscard]] virtual bool unsupported() const = 0;
};

#endif /* VMAF_NVDEC_H_ */
