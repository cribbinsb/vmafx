## Solo ruleset: zero reviews, pull-request bypass (2026-10-14)

- `.github/repository-security-policy.json` declares ruleset 22587111 as the forge reports it: review count 0,
  no last-push approval, bypass mode `pull_request` (ADR-3313). A rebase keeps these values; the security
  checker compares them with the live ruleset.
- `.config/lint-exceptions.d/solo-repository-bypass-mode.toml` is deleted. A branch that still carries it fails
  the checker as a stale entry; drop it when rebasing.
- No upstream file is touched.
- `strict_required_status_checks_policy` is `false` since 2026-12-26 (ADR-3672). A rebase keeps it; turn it on
  again only together with a removal of the merge queue. The merge-group step in `standards-gate.yml` that runs
  `check-candidate-legs.py --cut-head` replaces it for a release cut; keep both or neither.
