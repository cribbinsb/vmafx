- Pin ShellCheck for workflow and composite action linting so local runs and CI
  report the same findings
  ([`pinned_shellcheck.py`](scripts/lib/pinned_shellcheck.py));
  [`run_actionlint.py`](scripts/ci/run_actionlint.py) refuses caller
  `-shellcheck` and `--shellcheck` flags (use `SHELLCHECK_BIN` instead), as
  [`test_run_actionlint.py`](scripts/ci/tests/test_run_actionlint.py) checks.
