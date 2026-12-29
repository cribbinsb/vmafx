---
paths:
  - core/src/cuda/common.c
  - core/src/cuda/common.h
  - core/src/feature/cuda/speed_cuda_pipeline.c
  - core/src/feature/cuda/integer_cambi_cuda.c
  - core/src/feature/cuda/integer_vif_cuda.c
  - core/test/test_cuda_init_upload_order.c
  - core/test/test_cuda_init_upload_contract.py
invariant: Init-time tables go to device via vmaf_cuda_buffer_upload(), never bare cuMemcpyHtoD.
---
<!-- markdownlint-disable MD013 MD032 MD060 -->
# Init-time table uploads wait for the device

- **Rule:** table uploaded once at init (SpEED taps + lanczos4 weights,
  CAMBI LUT / TVI / weights / resize indices, any new one) ->
  `vmaf_cuda_buffer_upload()` (`core/src/cuda/common.c`) on extractor's own
  stream. Never bare `cuMemcpyHtoD`.
- **Why:** pageable `cuMemcpyHtoD` may return before DMA lands; ordered only
  on legacy stream. Extractor streams = `CU_STREAM_NON_BLOCKING`, no wait on
  legacy stream -> frame 0 kernels read table in flight (speed_chroma frame 0
  = 0 or wrong, CAMBI frame 0 wrong, under other GPU work).
- **Helper contract:** one context push; `cuMemcpyHtoDAsync` +
  `cuStreamSynchronize` under it; one pop. Push failure = nothing queued.
  Return 0 = table on device, visible to every stream; host buffer free.
  Failed sync = sticky context error -> init fails.
- **vif:** `vmaf_cuda_vif_upload_log2_table()` already waits on its stream
  before init returns; keep that wait.
- **Per-frame uploads:** stay async, ordered by stream/event; never host
  wait in submit (see [cambi](cambi.md)).
- **Guard, device:** `core/test/test_cuda_init_upload_order.c`: 40 rounds x 4
  instances beside copy-engine load in second context; every score of every
  frame == single run, single run == CPU twins. Can expose race under load,
  pass != race absent: unfixed code failed every run on author's machine; on
  RTX 4090 with SpEED + CAMBI uploads reverted 23/23 single runs and 40/40
  four-process runs passed. Cause of difference unknown.
- **Guards, no device:** `core/test/test_cuda_runtime_unwind.c` runs helper
  against fake driver whose copy lands only at sync of its stream (red every
  run without that wait); `core/test/test_cuda_init_upload_contract.py`
  refuses any bare `cuMemcpyHtoD` under `core/src`.
- **Guard skip:** only no driver library or no device; other driver errors,
  cleanup errors included, fail test.
