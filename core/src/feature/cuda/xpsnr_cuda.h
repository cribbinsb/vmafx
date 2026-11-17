/**
 *  Copyright 2026 nanocodec contributors
 *  SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 *  Launch geometry shared by xpsnr/xpsnr_score.cu and its host dispatch
 *  (xpsnr_cuda.c). One CUDA block reduces one XPSNR block (N x N luma
 *  samples and its two N/2 x N/2 chroma blocks) to its XpsnrSum values.
 */
#ifndef FEATURE_XPSNR_CUDA_H_
#define FEATURE_XPSNR_CUDA_H_

extern const unsigned char xpsnr_score_ptx[];

#define XPSNR_CUDA_BLOCK_X 32u
#define XPSNR_CUDA_BLOCK_Y 8u
/* The luma history ring: this frame, one back, two back. */
#define XPSNR_CUDA_HISTORY_SLOTS 3u

#endif /* FEATURE_XPSNR_CUDA_H_ */
