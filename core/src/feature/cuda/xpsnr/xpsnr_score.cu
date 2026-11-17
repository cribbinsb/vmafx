/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 *  CUDA kernel of the XPSNR feature extractor: the per-block sums of
 *  xpsnr_score.h (activity, filtered samples, SSE per plane) of one frame,
 *  computed as the CPU reference (xpsnr.c::block_sums) computes them. All
 *  sums are integers, so their order cannot change the result: the twin is
 *  exact. One CUDA block per XPSNR block writes its own sums (no atomics).
 *
 *  The kernel also stores this frame's luma into the history ring slot
 *  `cur_slot` for the next frames' temporal high-pass; it reads the frames
 *  one and two back from the two other slots (zero before the first frame).
 */

#include "cuda_helper.cuh"
#include "cuda/xpsnr_cuda.h"
#include "common.h"
#include "cuda_device_ptr.cuh"
#include "feature/xpsnr_score.h"

namespace
{

constexpr unsigned threads = XPSNR_CUDA_BLOCK_X * XPSNR_CUDA_BLOCK_Y;
constexpr unsigned warps = threads / 32u;

__device__ __forceinline__ const uint8_t *row_of(const VmafPicture &pic, unsigned plane, unsigned y)
{
    const void *data = pic.data[0];
    ptrdiff_t stride = pic.stride[0];
    if (plane == 1u) {
        data = pic.data[1];
        stride = pic.stride[1];
    } else if (plane == 2u) {
        data = pic.data[2];
        stride = pic.stride[2];
    }
    return static_cast<const uint8_t *>(data) + (size_t)y * stride;
}

/* Squared error of this thread's samples of block (bx, by) of `plane`. */
__device__ uint64_t thread_sse(const VmafPicture &ref, const VmafPicture &dis, unsigned plane,
                               unsigned n, unsigned plane_w, unsigned plane_h)
{
    const unsigned x1 = min((blockIdx.x + 1u) * n, plane_w);
    const unsigned y1 = min((blockIdx.y + 1u) * n, plane_h);
    uint64_t sse = 0;
    for (unsigned y = blockIdx.y * n + threadIdx.y; y < y1; y += XPSNR_CUDA_BLOCK_Y) {
        const uint8_t *r = row_of(ref, plane, y);
        const uint8_t *d = row_of(dis, plane, y);
        for (unsigned x = blockIdx.x * n + threadIdx.x; x < x1; x += XPSNR_CUDA_BLOCK_X) {
            const int diff = (int)r[x] - (int)d[x];
            sse += (uint64_t)(diff * diff);
        }
    }
    return sse;
}

/* Sum `value` over the block; the total is valid in thread 0. */
__device__ uint64_t block_sum(uint64_t value, unsigned long long *partial)
{
    unsigned long long v = value;
    for (int off = 16; off > 0; off >>= 1)
        v += __shfl_down_sync(0xffffffffu, v, off);
    const unsigned lid = threadIdx.y * blockDim.x + threadIdx.x;
    if ((lid & 31u) == 0u)
        partial[lid >> 5] = v;
    __syncthreads();
    unsigned long long total = 0;
    if (lid == 0u)
        for (unsigned w = 0; w < warps; w++)
            total += partial[w];
    __syncthreads(); /* `partial` is reused by the next sum */
    return total;
}

} // namespace

extern "C" {

__global__ void xpsnr_block_sums_8bpc(const VmafPicture ref, const VmafPicture dis,
                                      CUdeviceptr history, unsigned cur_slot, unsigned width,
                                      unsigned height, unsigned block, int second_order,
                                      CUdeviceptr sums)
{
    __shared__ unsigned long long partial[warps];
    const size_t plane = (size_t)width * height;
    uint8_t *ring = VMAF_CUDA_DPTR(uint8_t, history);
    uint8_t *cur = ring + cur_slot * plane;
    const uint8_t *prev1 = ring + ((cur_slot + 2u) % XPSNR_CUDA_HISTORY_SLOTS) * plane;
    const uint8_t *prev2 = ring + ((cur_slot + 1u) % XPSNR_CUDA_HISTORY_SLOTS) * plane;

    /* Luma: activity over the filtered (non-outermost) samples, and the
     * history store of every sample of the block. */
    const unsigned bx0 = blockIdx.x * block, by0 = blockIdx.y * block;
    const unsigned bx1 = min(bx0 + block, width), by1 = min(by0 + block, height);
    uint64_t activity = 0, filtered = 0;
    for (unsigned y = by0 + threadIdx.y; y < by1; y += XPSNR_CUDA_BLOCK_Y) {
        const uint8_t *row = row_of(ref, 0, y);
        for (unsigned x = bx0 + threadIdx.x; x < bx1; x += XPSNR_CUDA_BLOCK_X) {
            const size_t at = (size_t)y * width + x;
            const int c = row[x];
            if (x > 0u && y > 0u && x + 1u < width && y + 1u < height) {
                const uint8_t *above = row_of(ref, 0, y - 1u);
                const uint8_t *below = row_of(ref, 0, y + 1u);
                const int spatial = 12 * c - 2 * (above[x] + below[x] + row[x - 1u] + row[x + 1u]) -
                                    (above[x - 1u] + above[x + 1u] + below[x - 1u] + below[x + 1u]);
                const int temporal = second_order ? c - 2 * prev1[at] + prev2[at] : c - prev1[at];
                activity += (unsigned)abs(spatial) + XPSNR_TEMPORAL_WEIGHT * (unsigned)abs(temporal);
                filtered++;
            }
            cur[at] = (uint8_t)c;
        }
    }
    const unsigned chroma_w = (width + 1u) / 2u, chroma_h = (height + 1u) / 2u;
    const uint64_t values[XPSNR_SUMS_PER_BLOCK] = {
        activity,
        filtered,
        thread_sse(ref, dis, 0u, block, width, height),
        thread_sse(ref, dis, 1u, block / 2u, chroma_w, chroma_h),
        thread_sse(ref, dis, 2u, block / 2u, chroma_w, chroma_h),
    };
    unsigned long long *out = VMAF_CUDA_DPTR(unsigned long long, sums) +
                              ((size_t)blockIdx.y * gridDim.x + blockIdx.x) * XPSNR_SUMS_PER_BLOCK;
    for (unsigned i = 0; i < XPSNR_SUMS_PER_BLOCK; i++) {
        const uint64_t total = block_sum(values[i], partial);
        if (threadIdx.x == 0u && threadIdx.y == 0u)
            out[i] = total;
    }
}

} /* extern "C" */
