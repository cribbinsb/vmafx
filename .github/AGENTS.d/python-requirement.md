---
paths:
  - scripts/ci/test-classify-dependency-pr.sh
  - scripts/ci/tests/test_cuda_pin_single_source.py
  - scripts/ci/tests/test_renovate_file_patterns.py
  - pyproject.toml
  - renovate.json
  - scripts/ci/tests/test_renovate_review_hold.py
  - scripts/ci/test_git_fixture_isolation.py
  - scripts/dev/tests/test_relicense_fork_files.py
  - scripts/ci/test_fail_closed_ci.py
invariant: Root pyproject.toml keeps requires-python >=3.14 without patch component; renovate excludes root requires-python.
---
# Root Python requirement stays minor-series scoped

Root [`pyproject.toml`](../../pyproject.toml) is tool-only metadata, keeps
`requires-python = ">=3.14"`, without patch component. Dependabot updater
images can lag newest CPython patch, so patch-specific floor makes
automatic pip dependency graph fail before it can inspect any package.
Exact-root `pep621` rule in [`renovate.json`](../../renovate.json) disables updates
for that one `requires-python` entry. Keep workflow `setup-python` pins and real
package constraints independently managed; never broaden exclusion to
subdirectory `pyproject.toml` files.
