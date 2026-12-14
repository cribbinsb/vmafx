- **Changelog fragment check on push:** a push of a branch that merged
  `master` is no longer refused for listed fragments that `master` itself
  edited. On a ref range the check counts a fragment only when it also
  differs from the default branch, the scope the AGENTS.d co-change check
  uses
  ([`test_check_fragment_evidence_links.py`](scripts/ci/tests/test_check_fragment_evidence_links.py)).
