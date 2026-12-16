# The nanocodec branch of VMAFx

This branch (`nanocodec`) is the build of [VMAFx](https://github.com/VMAFx/vmafx)
that [nanocodec](https://github.com/cribbinsb/nanocodec) uses to score its
benchmark: VMAF v1 (`vmaf_v1.0.16`), MS-SSIM and PSNR on the GPU. It is
upstream VMAFx at `1068c69` (2026-11-11) plus the commits above it. The
changes are licensed, like VMAFx, under EUPL-1.2; new files carry
"Copyright 2026 nanocodec contributors".

## What it adds

- **A scoring server:** `vmaf --serve` keeps one CUDA process for many runs, and
  `--via-server` sends a run to it. This avoids per-run start-up cost when
  scoring thousands of short encodes.
- **Scoring a bitstream directly:** `--distorted-codec` decodes the distorted
  stream with NVDEC into device memory. The reference pictures are kept on
  the device across runs.
- **XPSNR:** a CPU `xpsnr` feature and its CUDA twin, `xpsnr_cuda`.
- **CUDA fixes and speed-ups:** the per-scale MS-SSIM term sums are added on
  the device, the init-time table uploads are waited for, scale-0 ADM is split
  across blocks, the CAMBI chunks are resized, and there is a resource cache
  for buffers, events and decoder sessions, with a bounded idle release.

## Agreement with libvmaf

In November 2026, an earlier build of this branch was checked against stock
libvmaf 3.2.1 on the CPU, on 200 held-out points (same model, same streams):

| Metric | Largest difference |
|---|---|
| VMAF | none |
| PSNR-YUV | 7e-15 dB |
| MS-SSIM | 3.9e-6 |

Since then, one commit changed results: `float_ms_ssim_cuda` now uses fp32
quotients and is not bit-exact. It was measured against the build before it:
per-frame MS-SSIM within 3.2e-8, and every other metric bit-identical. The
other changes are bit-identical.

**Known issue:** the GPU scorer is not run-to-run reproducible on a few points.
On 8 of 144 chart points, sequence VMAF moved by up to 0.037 on bit-identical
pictures. Treat sequence scores as reproducible to about 0.04 VMAF.

Built with CUDA as in upstream (`build-cuda`). The patches were written with AI
agents (Claude), and each was reviewed before use.
