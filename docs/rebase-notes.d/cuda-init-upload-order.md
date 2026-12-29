## CUDA init-time tables wait for their upload (2026-12-16)

`fix/cuda-init-upload-order`. `speed_cuda_pipeline.c` and `integer_cambi_cuda.c`
upload their init-time tables with `vmaf_cuda_buffer_upload()` (in
`core/src/cuda/common.c`), which queues the copy on the extractor's stream and
waits for it. **On sync or rebase**: keep that call; never restore a bare
`cuMemcpyHtoD` for a table, and route any new CUDA init-time table (including
one a Netflix port brings in) through the same helper. A pageable
`cuMemcpyHtoD` may return before its DMA lands and is ordered only on the
legacy stream, which the extractors' non-blocking streams do not wait for.
`test_cuda_runtime_unwind` (helper, fake driver),
`test_cuda_init_upload_contract` (no bare copy in the sources) and
`test_cuda_init_upload_order` (scores on a GPU) guard it.
