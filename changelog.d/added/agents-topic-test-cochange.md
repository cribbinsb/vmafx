- **`AGENTS.d` co-changed test check ([`agents_cochange_check.py`](scripts/docs/agents_cochange_check.py)).**
  Adds the `check-agents-cochange` `pre-commit` and `pre-push` hook, which checks changed
  `test_*.py`, `test-*.sh` and `*_test.go` files against every `AGENTS.d/<slug>.md` topic page and
  fails when an uncovered test names an explicit `paths:` entry changed in the same diff. Empty
  whole-tree runs print a one-line note and exit `0`; Git, front-matter and input-cap errors fail
  closed with exit `2`. Covered by [`test_agents_cochange_check.py`](scripts/docs/tests/test_agents_cochange_check.py)
  (`test-agents-cochange`) and documented in the [agents index guide](docs/development/agents-index.md#co-changed-test-check)
  and [local Git hooks guide](docs/development/pre-commit-hooks.md#topic-page-co-changed-test-check).
