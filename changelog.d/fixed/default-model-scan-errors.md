- **CI** now fails the [default model check](scripts/ci/check-default-model-single-source.sh)
  if Git cannot list the API documentation or search tracked files. A failed
  scan could previously report that all model defaults agreed.
