## Required aggregator takes one pass on pull requests (2026-12-24)

- `required-aggregator.yml` ends without waiting on `pull_request`;
  `aggregator-restart.yml` starts it again (ADR-3669). **On sync**: a workflow
  that gains a `pull_request` trigger goes into the `workflow_run` list of
  `aggregator-restart.yml` under its `name:`;
  `scripts/ci/tests/test_aggregator_restart.py` compares the two.
- The step names `Judged, starts again only after another workflow`,
  `Wait for sibling workflows + verify required-check outcomes` and
  `Block draft PRs from satisfying the required check` are read by
  `scripts/ci/aggregator_restart.py`. Rename them in both files.
