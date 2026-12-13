- **`AGENTS.d` co-changed test check after `master` merges ([`agents_cochange_check.py`](scripts/docs/agents_cochange_check.py)).**
  A branch that merged `master` failed `check-agents-cochange` on findings that were not its own:
  committing a merge whose resolution touched a test or an `AGENTS.d` page read the whole staged
  diff against `HEAD`, and pushing a `master` merge read the whole push range, so every test
  `master` brought in was checked again (hundreds of findings on one push). During a merge the
  check now keeps only the staged paths that also differ from every `MERGE_HEAD` commit, the
  resolution set `pre-commit` itself selects; a ref range keeps only the paths that also differ
  from the default branch (`origin/HEAD`, else `origin/master`). A `MERGE_HEAD` without a commit
  id fails closed with exit `2`. Covered by
  [`test_agents_cochange_check.py`](scripts/docs/tests/test_agents_cochange_check.py) and
  documented in the [agents index guide](docs/development/agents-index.md#co-changed-test-check).
