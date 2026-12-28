- **vmafx-tune:** The Go plan executor defaults to `yuv420p` when the caller
  omits the pixel format. If the temporary directory cannot be created, the
  executor [records a scoring error](pkg/tune/executor/executor_test.go)
  in the results file.
