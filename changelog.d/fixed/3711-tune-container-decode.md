- **vmafx-tune:** `auto --execute` now decodes a container reference once and
  each `.mkv` encode to Y4M before scoring, instead of passing both to the vmaf
  CLI, which reads only Y4M and raw YUV. The frame size comes from the decoded
  files, not from the plan, and a size mismatch between the two fails the score. Every cell used to fail its score step with exit 2; the executor
  [records a score failure](pkg/tune/executor/executor_test.go) if either
  decode fails (issue 3711). `--execute`
  refuses a raw `--src` with exit 2, because no flag gives its size.
