- **`vmafx-tune-go sidecar` keeps the ONNX model for the whole command.**
  The model session used to keep a 30 s load context that ended when setup
  finished, so every later prediction fell back to the analytical curve. It
  now lives on the command context, and the 30 s load timeout is gone.
  A fit saved by `sidecar --model` before this fix learned its correction
  against the analytical curve, and the default `predictor_v1` namespace
  still loads it. Before the next `sidecar --model` run, delete
  `predictor_v1/` under the sidecar cache directory (the `--cache-dir` you
  pass, else `${XDG_CACHE_HOME:-~/.cache}/vmaf-tune/sidecar/`; the
  `host-uuid` file beside it can stay), or pass a new `--predictor-version`
  such as `predictor_v2` on every later `sidecar --model` run: the old fit
  stays on disk under `predictor_v1` and loads again whenever the flag is
  left out. Runs without `--model` need no reset. Test:
  `TestBuildSidecarPredictorKeepsCommandContext` in
  [`sidecar_test.go`](cmd/vmafx-tune/cmd/sidecar_test.go).
