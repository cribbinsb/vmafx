## FFmpeg n9.1 and shared fix series v0.8.0 (2026-12-29)

Patch 0030 rebuilds `tonemap_opencl` when transfer, primaries, matrix,
range, chroma location or Dolby Vision mode change mid-stream. It cleans
up after failures and rejects unsupported values on any frame with `ENOSYS`.
Patch 0042 lets older libaom versions build and encode. Only `-qpfile`
on `libaom-av1` needs libaom 3.13.0 or newer.
Patches 0045 and 0046 support Vulkan-Headers 1.4.370 and clean up a
partially initialized execution pool. The FFmpeg base stays at
`74e4393595cf2b5857f0da925c4e0dd74ea306e5`. Refreshing the four local
patches after all 46 shared patches changes only the blob IDs and hunk
positions in patches 0003 and 0004.

Run `python3 scripts/ci/ffmpeg_patch_stack.py --check` to reproduce tree
`7a69b34243f2f77aed77c5339eb62765335e4229`. This checks source replay.
The release notes list software-device coverage. The shipped patch 0030
test record also reports runs on an RTX 4090 and an Arc A380, and
inconsistent Dolby Vision output on Intel's CPU OpenCL runtime.
The source replay does not verify hardware behaviour for either patch.
