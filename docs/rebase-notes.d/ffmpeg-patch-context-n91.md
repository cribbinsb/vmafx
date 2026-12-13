## FFmpeg patches 0003 and 0004 use context FFmpeg n9.0.2 and n9.1 share (2026-12-11)

- `ffmpeg-patches/0003-add-vmafx-filter.patch`: the `enabled libvmafx` check in
  `configure` follows the `libvorbis` check, and the `VMAFX` and `VMAFX_TUNE`
  object lines in `libavfilter/Makefile` precede the `VMAFMOTION` line.
  `0004-add-vmafx-pre-filter.patch` adds the `VMAFX_PRE` line after
  `VMAFX_TUNE`. FFmpeg n9.1 rewrote the `libvmaf` check and added a `VQE_AMF`
  line, both inside the old hunk context.
- **On a refresh or a conflict**: keep these lines where both releases carry
  the same three lines around them, so the stack applies on the pinned n9.0.2
  series and on the n9.1 series of `vidiko/ffmpeg-patches` until the pins move.
  `python3 scripts/ci/ffmpeg_patch_stack.py --check` replays the pinned base.
