- Reuse one isolated Git checkout across the [default model regression cases](scripts/ci/tests/test-default-model-single-source.sh).
  Each case returns to the same snapshot and checks for leftover files before the next case runs.
