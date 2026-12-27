---
paths:
  - .github/workflows/security-scans.yml
  - scripts/ci/test_security_workflow_contract.py
  - .semgrep.yml
  - requirements/locks/build.txt
  - scripts/ci/tests/test_semgrep_cleanup_process_control.py
  - scripts/ci/tests/test_semgrep_new_session_leader_kill.py
  - scripts/ci/tests/test_semgrep_float_identity.py
invariant: .semgrep.yml owns Semgrep OSS; CodeQL builds in runner.temp; event in concurrency; every CodeQL language, every event.
---
# Security scans workflow invariants (Semgrep, CodeQL, OSV)

## Semgrep SARIF authority split (ADR-1314)

Code Scanning upload under required `Semgrep OSS` identity: repository-owned
`.semgrep.yml` result only. Moving registry packs `p/cwe-top-25`, `p/c`,
`p/python` = advisory discovery input: scan keeps `continue-on-error: true`,
SARIF stays ordinary workflow artifact. No `semgrep-registry` Code Scanning
category without superseding ADR with reproducibly pinned policy.

Security Scans concurrency group includes `github.event_name` between
workflow name and ref. Scheduled scan and master push both use
`refs/heads/master`; without event discriminator, each cancels other's
CodeQL coverage. Master: ref slot = SHA, `cancel-in-progress` =
`github.ref != 'refs/heads/master'` (ADR-1673) -> only superseded PR runs
collapse; keep
`scripts/ci/test_security_workflow_contract.py` in always-on Rules gate.

## Meson configure precedes CodeQL extraction (ADR-1222 / Alert 1279)

[`security-scans.yml`](../workflows/security-scans.yml) `codeql-cpp` job:
`meson setup` before `github/codeql-action/init`; build directory outside
checkout, in `${{ runner.temp }}/build`. Configure step installs Meson and
Ninja through repository hash lock `requirements/locks/build.txt`; keep
root-relative lock path when step leaves `core/`.
Configure outside extraction -> Meson compiler probe snippets (`testfile.c`)
stay out of CodeQL extraction database (closes hosted probe alert 1279,
historical alert 1278, pre-merge alerts 1232–1235). Build root in
`${{ runner.temp }}/build` -> generated build artifacts not indexed as
repository source. **Rebase or workflow sync:** `meson setup` stays before
`codeql-action/init`; no configure inside `$GITHUB_WORKSPACE`.

## Every CodeQL language on every event (ADR-3294)

`codeql-cpp`, `codeql-python`, `codeql-actions`: `init` + `analyze` steps carry
no `if:`; no impact planner in these jobs. Skipped category -> GitHub `CodeQL`
check neutral ("configuration not found") -> aggregator blocks (ADR-3293).
Draft skip via job-level `needs.tier.outputs.light` stays. Guard:
`scripts/ci/test_security_workflow_contract.py`
(`test_codeql_analyses_every_language_on_every_event`).

## OSV Lockfiles: canary before gate

`osv-lockfiles` job: required (`# required-aggregator`, `'OSV Lockfiles'`
in required-aggregator.yml); runs on push, pull request, merge group.
Step order fixed: install pinned osv-scanner (`OSV_SCANNER_VERSION`,
`OSV_SCANNER_SHA256` from build-config.env, `sha256sum -c -`) -> canary
(planted `filelock==4.2.7` lock in `RUNNER_TEMP`; exit 1 expected, else
red) -> gate over every manifest lock (`scripts/ci/osv-lockfile-gate.py`, no
`--lock`). No `continue-on-error`, no impact planner, no `if:` after
install. Gate exit 2 = scan incomplete, never pass. Advisory without fix
-> `[[IgnoredVulns]]` in osv-scanner.toml plus OpenVEX statement; no
skipped step. Guard: `scripts/ci/test_security_workflow_contract.py`
(`test_osv_lockfile_gate_runs_pinned_and_proves_itself`). Detail:
docs/development/dependency-advisories.md.
