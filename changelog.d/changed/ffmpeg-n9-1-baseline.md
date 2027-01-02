- FFmpeg builds now use `n9.1` with shared fix series `v0.8.0`.
  The nightly refresh passes again.
  [`Containerfile.vmafx`](Containerfile.vmafx) now follows the
  [FFmpeg pin](build-config.env) on every refresh.
  Known limitation, unchanged since 0.1.0: with `udu_sei=1`, `h264_nvenc`
  and `hevc_nvenc` can write user data SEI of mostly zero bytes that a
  decoder cannot read. The 0.1.0 notes say that such SEI is dropped; it is not.
