/* Copyright 2026 nanocodec contributors
 * SPDX-License-Identifier: EUPL-1.2
 *
 * The reference input of a device-scored run (`--distorted-codec`): raw 8-bit
 * 4:2:0 frames read from the reference file straight into device pictures.
 *
 * Many runs score against the same reference clip, so a `--serve` process
 * keeps each uploaded reference picture on the device, keyed by the file
 * (device, inode, size, modification time) and the frame index, least
 * recently used first out, within VMAFX_REFERENCE_CACHE_MIB of device memory
 * (default 8192; 0 turns the cache off). A hit costs neither the file read nor
 * the upload. A reference that is not a regular file (a FIFO) is read in
 * order and never cached.
 */
#ifndef VMAF_REFERENCE_H_
#define VMAF_REFERENCE_H_

#include <memory>
#include <string>

#include "libvmaf/libvmaf.h"
#include "vmafx/vmafx.h"

class ReferenceInput
{
  public:
    /* nullptr and `why` set when the file cannot be read. */
    static std::unique_ptr<ReferenceInput> open(const char *path, unsigned width, unsigned height,
                                                VmafxDevice *device, std::string *why);
    virtual ~ReferenceInput() = default;

    /* The next reference picture, on the device: 0, 1 at the end of the file,
     * -1 on an error (`error()`). */
    [[nodiscard]] virtual int next(VmafPicture *pic) = 0;
    [[nodiscard]] virtual const std::string &error() const = 0;
};

/* An idle server shrinks the reference cache to its idle floor, or with `all`
 * (runs wait for device memory) evicts every reference not in use; false when
 * the context push failed (nothing evicted). */
bool reference_release_idle(bool all);

#endif /* VMAF_REFERENCE_H_ */
