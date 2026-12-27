- **CI** — the Required Checks Aggregator no longer holds a runner on a pull
  request while the other checks are queued or running. It ends at once and
  starts again when they have completed
  ([restart script](scripts/ci/aggregator_restart.py)).
