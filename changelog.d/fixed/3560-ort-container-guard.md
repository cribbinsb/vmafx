- **CI:** The ONNX Runtime container guard now refuses indirect helper calls
  that could bypass its version-pin check. Container `RUN` instructions may
  contain only the pinned helper call, an `ORT_VERSION` assignment, or
  `ldconfig`; sourced files, `--print-pin`, and the module invocation form are
  refused, and a shell script copied into the image remains outside the
  guard's scope as documented in ADR-3561 ([guard](scripts/ci/check_ort_tarball_pins.py),
  [tests](scripts/ci/tests/test_ort_tarball_single_source.py)).
