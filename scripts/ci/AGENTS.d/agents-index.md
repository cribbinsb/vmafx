---
paths:
  - scripts/docs/agents_index.py
  - scripts/docs/agents_migration_check.py
  - scripts/docs/agents_cochange_check.py
  - scripts/docs/tests/test_agents_index.py
  - scripts/docs/tests/test_agents_cochange_check.py
invariant: Generated AGENTS.md indexes render from AGENTS.d/ only; co-changed tests naming explicit paths join paths:.
area: gates
---
<!-- markdownlint-disable MD013 MD060 -->
# `AGENTS.d` index generator and co-change check (ADR-1454)

- Index rendering (`scripts/docs/agents_index.py`): never hand-edit generated `AGENTS.md` or `AGENTS-<area>.md`; edit `AGENTS.d/<slug>.md` or `_index.md`, then run `make docs-fragments-write`.
- Budgets (ADR-1454): index 16000 bytes, page 12000 bytes, `invariant:` 120 chars, 24 `paths:` entries; invalid source exits `65`, stale index exits `1`.
- Co-change gate (`scripts/docs/agents_cochange_check.py`, hook `check-agents-cochange`): reuses `split_front_matter` and `parse_front_matter` from `agents_index.py`; never add second front-matter parser.
- Diff-only scope: inspects `PRE_COMMIT_FROM_REF...PRE_COMMIT_TO_REF` or `git diff --cached` (`--diff-filter=ACMR`); during a merge only staged paths that differ from every `MERGE_HEAD` commit (pre-commit's resolution set); a ref range keeps only paths that also differ from `origin/HEAD` (else `origin/master`), so a pushed `master` merge does not count `master`'s changes; empty diff prints one-line note and exits `0`; findings exit `1`, Git/cap errors exit `2`.
- Guide: [agents-index.md](../../../docs/development/agents-index.md).
