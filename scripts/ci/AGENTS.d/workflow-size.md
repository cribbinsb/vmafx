---
paths:
  - scripts/ci/check-workflow-size.py
  - scripts/ci/tests/test_check_workflow_size.py
  - scripts/ci/tests/test_praetor_hashed_files_lf.py
  - .gitattributes
invariant: Workflow byte bound is measured on LF-normalized bytes (the committed blob); workflow files check out as LF.
area: gates
---
<!-- markdownlint-disable MD013 MD060 -->
# Workflow byte-size bound

`check_workflow_sizes()` measures bytes after CRLF -> LF, never
`stat().st_size`: GitHub reads the committed LF blob, and a
`core.autocrlf=true` checkout adds one byte per line. `.gitattributes` pins
`.github/workflows/*.yml` / `*.yaml` to `eol=lf`; keep both halves. Fixtures:
`test_crlf_checkout_measured_by_lf_blob_size` in
`tests/test_check_workflow_size.py` (measurement),
`test_every_workflow_keeps_lf` in
`tests/test_praetor_hashed_files_lf.py` (attributes, `.yaml` included).
