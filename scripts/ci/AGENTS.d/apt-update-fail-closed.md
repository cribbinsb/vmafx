---
paths:
  - scripts/docs/tests/test_state_ledger_readers.py
  - scripts/ci/tests/test_markdownlint_fragment_scope.py
  - scripts/githooks/tests/test_commit_msg_stage.py
  - scripts/ci/test_fail_closed_ci.py
  - scripts/ci/tests/test-apt-install-cached.sh
  - scripts/ci/*install-*.sh
  - scripts/dev/tidy-lane.sh
  - scripts/release/tests/test-docker-image-runtime-contract.sh
  - scripts/setup/*.sh
  - test/e2e/incus-kind-vm.sh
  - .github/workflows/*.yml
  - .github/actions/*/action.yml
  - Dockerfile*
  - Containerfile.vmafx
  - dev/Containerfile
  - docker/Dockerfile.*
  - docker/dev/ubuntu-*.Dockerfile
  - mcp-server/vmaf-mcp/Dockerfile
  - .pre-commit-config.yaml
  - scripts/ci/tests/test_check_windows_c_syntax_new.py
  - scripts/ci/tests/test_*_lock*.py
  - scripts/ci/test_git_fixture_isolation.py
  - scripts/ci/tests/test_semgrep_new_session_leader_kill.py
  - scripts/ci/tests/test_tidy_lane_container.py
invariant: ADR-3537 enforces fail-closed flags on every tracked apt refresh command (continuation lines joined).
area: gates
---
# APT index refresh fail-closed contract (ADR-3537)

`AptUpdateFailClosedContract` in `scripts/ci/test_fail_closed_ci.py` enforces
[ADR-3537](../../../docs/adr/3537-apt-update-fail-closed.md) across every
tracked apt refresh command (continuation lines joined) via
`apt_update_problems(path, text)` and `apt_update_contract_problems(root)`.

Scope = `ci_text_paths(root)` (`git ls-files -z`: `.yml`, `.yaml`, `.sh`,
`.bash`, `*.Dockerfile`, `*.Containerfile` suffixes; `Dockerfile*` and
`Containerfile*` basenames; `docker/OtherDockerfile` excluded; 1,864-file
bound; shared with ADR-3533). Reuses `fail-closed-ci-contract` hook in
`.pre-commit-config.yaml` and `DisposableRepoTestCase` fixture isolation.

Checker folds `\` continuations (200-line bound), tokenises with `shlex` across
operators (`;`, `&&`, `||`, `|`, `&`, `(`, `)`) and 8-item nested `-c` queue
(unbalanced quotes fail), and matches exact token `update`. Every refresh
requires lowercase `apt-get`, `--error-on=any`, and last `Acquire::Retries`
exactly `APT_ACQUIRE_RETRIES` (30, ADR-3660); non-regular tracked paths and
workflow or action `sudo apt-get ... update` calls fail closed. Comment
mentions of `apt-get ... update` fail closed too; reword comments to
`apt index refresh`. `apt-install-cached.sh refresh` lists APT files and
non-comment source fields before filtering. Keep each `.list` / `.sources`
file with only allow-listed `http`/`https` URI hosts, or no URI. `mirror+file:`
URI (hosted-runner `ubuntu.sources`): read the local list, print entries, keep
only if it exists and every entry passes; remote mirror lists drop. Log removed
files and their URIs. Leave the main sources file alone. Write `80ci-retries`;
use sudo only when non-root.
`APT_SOURCES_DIR` / `APT_SOURCES_LIST` override fixture paths. Both LLVM source
modes call shared `refresh`. [ADR-3660](../../../docs/adr/3660-apt-retry-window-and-queue-bound.md).

Successful update -> require `apt-cache policy` release with `o=Ubuntu`.
Missing origin -> list sources, wait up to 60 s for cloud-init if available,
log its status, filter and update once more. Still missing -> list sources,
exit 69 and name the missing Ubuntu package index. Source provisioning stays
with the runner image.

Archive refresh failure -> exit with refresh status before apt.llvm.org (ADR-3537).
`apt-cache show` miss or archive install failure -> fallback. `if` guards both
steps against `set -e` exits.
`InstallStepContract` plants mutants for both directions in
`test_refresh_check_rejects_a_fallback_on_refresh_failure` and
`test_fallback_check_rejects_unguarded_archive_steps`.

- `sudo` -> `bash`/`sh`/`dash`/`zsh`/`ksh` clause: nested `-c` inherits `sudo`.
- `env` `-S` / `--split-string` (`-SX`, `-iS` clusters): expanded once per `env`
  token (`<= 8`) via `shlex` before `apt` and `sudo` checks; bad quotes ->
  error.
- `-o` / `--option` `APT::Update::Error-Mode` (any case or spelling) -> error.
- Hosted YAML parse failure, duplicate scalar mapping key (2nd-key line), or
  non-`|` multi-line `run` apt refresh -> error.

Diagnostics:

```text
<path>:<line>: apt-get update must fail on index errors: add --error-on=any -o Acquire::Retries=30 (ADR-3537, ADR-3660)
<path>:<line>: hosted-runner apt refresh must run through scripts/ci/apt-install-cached.sh refresh or install (it drops the runner's Microsoft/Azure sources first; ADR-3537)
<path>:<line>: multi-line run scalar holding an apt refresh must be a literal block (run: |) so each command sits on its own line (ADR-3537)
<path>:<line>: hosted workflow or action YAML does not parse; the apt refresh contract cannot read its run blocks (ADR-3537)
<path>:<line>: hosted workflow or action YAML contains a duplicate mapping key (ADR-3537)
<path>: tracked CI text path is not a regular file; the contract cannot read it
```
