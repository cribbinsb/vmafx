- Reviewed Renovate updates now carry `hold`
  ([`renovate.json`](renovate.json)). The catch-all rule omits the label so
  automerged updates can land. Regression tests
  ([`test_renovate_review_hold.py`](scripts/ci/tests/test_renovate_review_hold.py))
  detect missing reviewed rules, missing or misplaced holds, holds that can
  reach automerged updates, unsupported selectors on review or automerge rules,
  and `overrideDatasource`, `overrideDepName`, or `overridePackageName`
  overrides on any package rule. The merge train guard
  ([`merge_train_guard.py`](scripts/dev/merge_train_guard.py)) now refuses pull
  requests that carry `hold`.
