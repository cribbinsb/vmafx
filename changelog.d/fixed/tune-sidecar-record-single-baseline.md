- **`vmafx-tune-go sidecar record` uses one VMAF prediction per capture.** The
  reported baseline and residual now match the values used to update the
  saved sidecar fit. Test: `TestSidecarRecordUsesSingleBaseline` in
  [`sidecar_test.go`](cmd/vmafx-tune/cmd/sidecar_test.go).
