---
paths:
  - scripts/docs/tests/test_state_ledger_readers.py
  - scripts/ci/tests/test_python_dependency_locks.py
  - scripts/ci/tests/test_markdownlint_fragment_scope.py
  - scripts/ci/tests/test_check_render_on_master.py
  - scripts/githooks/tests/test_commit_msg_stage.py
  - scripts/ci/test_fail_closed_ci.py
  - .pre-commit-config.yaml
  - .github/workflows/lint-and-format.yml
  - .github/workflows/nightly.yml
  - scripts/ci/tests/test_check_windows_c_syntax_new.py
  - core/test/test_meson_secret_env_sanitization.py
  - scripts/ci/test_git_fixture_isolation.py
  - scripts/ci/tests/test_semgrep_new_session_leader_kill.py
invariant: ADR-3533 ban: tracked YAML/shell, `Dockerfile*`/`Containerfile*`, `*.Dockerfile`/`*.Containerfile`; comments/data count.
area: gates
---
# Launchpad source text ban (ADR-3533)

`LaunchpadPPAContract` owns source-registration text ban. One case-insensitive
regex: `add-apt-repository`, `apt-add-repository`, `\bppa:`,
`ppa\.launchpad(?:content)?\.net`. One finding per matching physical line:
path, line, matched text, archive-install guidance.

Scope = `ci_text_paths(root)` (`git ls-files -z`, repository-wide): `.yml`,
`.yaml`, `.sh`, `.bash` suffixes; `*.Dockerfile`, `*.Containerfile` suffixes;
basenames starting `Dockerfile` or `Containerfile` (`docker/OtherDockerfile`
excluded). No directory exemptions. Tracked non-regular paths, symlinks
included -> explicit skip diagnostic, target never read. UTF-8 reads ->
replacement decoding. Git failure -> error, never empty success.
File bound = 1,864; measured 466 tracked source paths on 2026-11-11 x4.

No YAML or shell parsing. Comments, echo output, heredoc data, variable
assignments, nested commands, anchors and merge keys -> text rules only.
Mentions -> ADR-3533 wording without banned text. Empty files and unmatched
quotes without banned text -> allowed.

Keep `fail-closed-ci-contract` hook trigger aligned with source-path scope;
retain test-file and tox triggers. Fixtures: positive, negative, boundary;
tracked temporary repositories, exact file:line diagnostics, failed Git
listing, count overflow, relocated actions, aliases, both source hosts.
Planted tidy registration -> rejection; current tracked tree -> no findings.
Temporary repositories strip every inherited `GIT_*` variable, disable caller
system/global configuration, hooks and signing; poisoned repository, index and
configuration variables regression keeps that isolation. Listing env =
`listing_git_environment(root)`: this checkout -> caller env (hook index);
any other root -> no `GIT_*`, `GIT_CONFIG_NOSYSTEM=1`,
`GIT_CONFIG_GLOBAL=os.devnull`. Malformed caller `~/.gitconfig` and XDG config
regression keeps fixture listing working.
