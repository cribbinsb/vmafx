- [FFmpeg 9.1 builds](build-config.env) now use the stable [v0.8.0 shared patches](https://github.com/vidiko/ffmpeg-patches/releases/tag/v0.8.0).
  `tonemap_opencl` rebuilds its program when colour properties or Dolby
  Vision mode change mid-stream. Older libaom versions build again.
  Only `-qpfile` on `libaom-av1` needs libaom 3.13.0 or newer.
  The series supports Vulkan-Headers 1.4.370 and releases resources
  when Vulkan execution pool setup fails.
