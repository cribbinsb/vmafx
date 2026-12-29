- **Renovate no longer mixes coupled updates into the catch-all pull request.**
  Python floors in `pyproject.toml` now move in the same pull request as their
  lock, and patch updates of these floors merge by themselves once their checks
  pass. `python/requirements.txt` moves with `python/pyproject.toml`, and a new
  black release no longer breaks the Python 3.10 floor of the tester package.
  A new CUDA release gets its own reviewed pull request, the OpenTelemetry
  collector moves in all its files at once, and the empty image tags in the Helm
  chart values are left alone. The Kubernetes Go modules stay below 0.38 until
  controller-runtime supports it. See
  [`docs/development/dependency-bot.md`](docs/development/dependency-bot.md).
