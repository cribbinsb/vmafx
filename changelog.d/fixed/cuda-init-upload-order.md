- **CUDA:** `speed_chroma_cuda`, `speed_temporal_cuda` and `cambi_cuda` wait
  for their init-time tables to reach the device before frame 0 runs. The
  tables were copied with a pageable `cuMemcpyHtoD` that is not ordered
  against the extractors' non-blocking streams, so frame 0 could score from a
  table still in flight (`speed_chroma` 0 or wrong on frame 0 while other
  processes used the GPU). Code:
  [`vmaf_cuda_buffer_upload()`](core/src/cuda/common.c); tests:
  [`test_cuda_runtime_unwind.c`](core/test/test_cuda_runtime_unwind.c),
  [`test_cuda_init_upload_contract.py`](core/test/test_cuda_init_upload_contract.py)
  and, on a GPU,
  [`test_cuda_init_upload_order.c`](core/test/test_cuda_init_upload_order.c).
