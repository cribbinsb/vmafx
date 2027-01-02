<!-- markdownlint-disable MD013 -->
# Local Git hooks

Run `make install-hooks` from the checkout or linked worktree you use.
The installer requires Python with `pre-commit` installed in the active
environment and prepares the configured hook environments before replacing
any hooks. `make hooks-install` remains an alias. Install `pre-commit` from
the hash lock, which also carries `reuse` for the `reuse-lint` check:

```bash
python3 -m pip install --require-hashes -r requirements/locks/pre-commit.txt
```

Lefthook owns four hooks next to the `pre-rebase` dispatcher; install it first,
as described in [Lefthook and the governance hooks](#lefthook-and-the-governance-hooks).

The installer writes regular dispatcher files to Git's effective hooks
directory, including a configured `core.hooksPath`. Each invocation finds
its current worktree with Git. Removing the worktree used for installation
therefore cannot break hooks in the surviving checkout.

## Lefthook and the governance hooks

[`lefthook.yml`](../../lefthook.yml) owns `pre-commit`, `commit-msg`,
`post-commit` and `pre-push` ([ADR-1249](../adr/1249-praetor-governance-adoption.md)
and its [`commit-msg` status update](../adr/1249-praetor-governance-adoption.md#status-update-2026-11-25-lefthook-owns-commit-msg)).
Its `pre-commit`, `commit-msg` and `pre-push` jobs run the corresponding
pre-commit framework stage through `scripts/git-hooks/framework-hooks.sh`, next
to the praetor governance checks on `pre-commit` and `pre-push`
(`compile-context --verify`, `audit`, `hiss coverage --verify`, and `dedupe scan` through
`scripts/git-hooks/dedupe-scan.sh`).
`post-commit` synchronises private state. `make install-hooks` installs the
`pre-rebase` dispatcher (worktree drift guard) and leaves lefthook's shims in
place, installing `pre-commit`, `commit-msg` and `pre-push` dispatchers only
where lefthook does not own them. Install lefthook first, then the dispatchers:

```bash
lefthook install
make install-hooks   # reports "left lefthook's .../pre-commit in place"
```

`make install-hooks` leaves the hooks lefthook wrote in place
([ADR-2012](../adr/2012-lefthook-windows-host.md)). In the opposite
order it stops at the first hook it did not write, for example Git LFS's
`pre-push`.

After pulling a change to `lefthook.yml`, run `lefthook install` once.
Lefthook writes one Git hook shim for each stage it manages (`pre-commit`,
`commit-msg`, `post-commit` and `pre-push`), and every shim sources the `rc:`
file that `lefthook.yml` names before lefthook starts. Until the shims match
the new configuration, a new stage may not run, and a stage may start without
the hook arguments that the `rc:` file exports.
`scripts/githooks/tests/test_hook_guide.py` fails when `lefthook.yml` declares
a Git hook stage that this paragraph does not name.

The governance hooks run `praetorctl` at the engine commit pinned as
`PRAETOR_REF` in `.github/workflows/standards-gate.yml`, and they find it
themselves. Each one calls `sh .config/lefthook/engine.sh <arguments>`. The
launcher reads the pin and runs the engine installed under
`${XDG_CACHE_HOME:-$HOME/.cache}/praetor/engine/<pin>`. The first hook after
a pin move installs that engine with `go install`, so it needs the Go
toolchain and network access once per pin (limit
`PRAETOR_ENGINE_INSTALL_TIMEOUT` seconds, default 300). A pin the launcher
cannot read, or an install that fails, ends the hook: no engine from `PATH`
runs in its place. Details:
[Moving the praetor pin](praetor-gate.md#moving-the-praetor-pin).

`make verify-all` and a `praetorctl` command you type still run the engine
on `PATH`. A newer engine can fail an unchanged tree, so for those put the
pinned build first on `PATH`:

```bash
ref=$(sed -n 's/^  PRAETOR_REF: //p' .github/workflows/standards-gate.yml)
GOBIN="$HOME/go/bin-pinned" go install "github.com/cordanaLLM/praetor/cmd/standardsctl@$ref"
cp "$HOME/go/bin-pinned/standardsctl" "$HOME/go/bin-pinned/praetorctl"  # add .exe on Windows
export PATH="$HOME/go/bin-pinned:$PATH"
```

Two lefthook behaviours affect every checkout that shares the Git directory:

- `lefthook run <hook>` installs the hook shims first unless you pass
  `--no-auto-install`. Linked worktrees share one hooks directory, so a trial
  run in a worktree installs lefthook for the main checkout too.
- `lefthook uninstall` rewrites `.claude/settings.json` and `.codex/hooks.json`
  with sorted keys even when it removes nothing. Both files are committed in
  that form, so the rewrite leaves them unchanged; keep them that way
  (`json.dumps(indent=2, sort_keys=True)` plus a newline).
  `scripts/githooks/tests/test_install.py` checks it.

Keep every `run:` value in `lefthook.yml` on one line and free of double quotes.
On Windows lefthook passes it to `sh -c` without escaping, so a double quote
ends the script early; put logic in a script under `scripts/git-hooks/`
instead. Lefthook also substitutes custom `{1}` placeholders into `sh -c`
without shell-escaping Git's hook arguments, so `commit-msg` omits `{1}` and
`framework-hooks.sh` resolves the message file from Git itself. The same test
enforces both rules.

## Windows hosts

The hooks run in Git for Windows' Bash. Set up a checkout once:

1. Clone with `core.autocrlf=false` and `core.eol=lf`
   (`git clone -c core.autocrlf=false -c core.eol=lf ...`). Several gates
   compare generated files byte for byte against their LF form. Git for
   Windows' default `core.autocrlf=true` checks them out with CRLF, and so does
   `core.autocrlf=false` alone: `* text=auto` in `.gitattributes` then uses
   `core.eol`, whose default is the platform's CRLF. The files `praetorctl`
   hashes or compares byte for byte (the archetypes `.standards.lock` pins,
   `.standards.*`, `AGENTS.md`, its compiled targets and the agent personas)
   carry `eol=lf` rules, so `hiss-audit` and `context-check` pass whatever the
   clone's settings; `scripts/ci/tests/test_praetor_hashed_files_lf.py` keeps
   the list complete.
2. Create a Python 3.14 virtualenv from the hash lock:

   ```bash
   py -3.14 -m venv .venv
   .venv/Scripts/python.exe -m pip install --require-hashes -r requirements/locks/pre-commit.txt
   ```

   `framework-hooks.sh` prefers `.venv/Scripts/pre-commit.exe` (or
   `.venv/bin/pre-commit` elsewhere) over `pre-commit` on `PATH` and puts the
   virtualenv first on `PATH` for the checks, so `reuse` resolves without
   activating it. The lock installs `reuse` with `charset-normalizer`, because
   reuse cannot use `python-magic` on Windows.
3. Put lefthook v2 on `PATH`, at the release `LEFTHOOK_VERSION` in
   `build-config.env` names for CI
   (`go install github.com/evilmartians/lefthook/v2@<that version>`). The governance
   hooks call the launcher with `sh` and install the pinned engine with Go,
   so both must be on `PATH`. For `make verify-all`, put the pinned
   `praetorctl` first on `PATH`, as above.
4. Install from a shell with the virtualenv active
   (`source .venv/Scripts/activate`): `lefthook install`, then
   `bash scripts/githooks/install.sh` (the command behind `make install-hooks`).
   Lefthook's `pre-commit`, `commit-msg` and `pre-push` jobs run through
   `framework-hooks.sh` and find `.venv` themselves. The installer keeps a
   configured Lefthook shim at `.git/hooks/commit-msg`. If Lefthook does not own
   that hook, the installer places the dispatcher there, which finds `pre-commit`
   on `PATH`. A shim for a stage the Lefthook config no longer names is stale.
   The installer moves it to a `<hook>.vmafx-stale-<time>-*` backup beside the
   original path and installs a dispatcher for `pre-commit`, `commit-msg`,
   `pre-push`, or `pre-rebase`, leaving other stage paths empty. When
   `LEFTHOOK_CONFIG` is non-empty or the installer cannot determine the stage
   list, it prints the reason and leaves every shim in place.
   An unrecognized custom hook blocks installation.
5. For pushes, install the push-stage tools into the same virtualenv:
   `requirements/locks/mypy.txt` (with `--require-hashes`) and
   `docs/requirements.txt` for the MkDocs strict build. `govulncheck` on
   `PATH` enables the `security` job; without it the job reports a skip.

Check the result with `lefthook run pre-commit --no-auto-install` on a staged
change. A few fixture tests assume POSIX tools and skip on Windows with the
reason printed; the Linux CI jobs still run them. Others still fail on Windows
and run only when `Makefile`, `.pre-commit-config.yaml` or their own files
change; see `T-HOOKS-WINDOWS-POSIX-FIXTURES-2026-09-30` in
[docs/state.md](../state.md) and
[ADR-2012](../adr/2012-lefthook-windows-host.md).

## Installed checks

| Git event | Lefthook (`lefthook.yml`) | Dispatcher (`Framework` mode, default) | Dispatcher (`Native` mode) |
| --- | --- | --- | --- |
| `pre-commit` | `framework-hooks.sh pre-commit` plus governance checks | Configured formatters and checks | Three native formatters |
| `commit-msg` | `framework-hooks.sh commit-msg` (Conventional Commits and DCO sign-off) | Conventional Commits validation, DCO sign-off and four checks of the message file | Same framework checks |
| `pre-push` | `framework-hooks.sh pre-push {1} {2}` plus governance checks | The DCO sign-off check first, then, if it passes, all other configured push checks | Same framework checks |
| `pre-rebase` | Not declared (`make install-hooks` owns it) | Agent worktree drift guard | Same guard |

`framework-hooks.sh` (`pre-push`) and the ADR-1241 dispatcher forward Git's
arguments and pushed-ref input to `pre-commit hook-impl`. The framework selects
checks and changed files from `.pre-commit-config.yaml`.

At `commit-msg`, `lefthook.yml` passes no `{1}` placeholder to
`framework-hooks.sh`: lefthook substitutes Git hook arguments raw into its
`sh -c` command string without shell-escaping custom templates, so an
apostrophe in a repository or linked-worktree path would break quoting or
expand shell syntax. Instead, `lefthook.yml` sets
`rc: .config/lefthook/hook-args.rc`, which every lefthook hook shim sources
before starting lefthook to export Git's first hook argument as
`VMAFX_GIT_HOOK_ARG1`. Called without a file argument, the bridge validates
`VMAFX_GIT_HOOK_ARG1` (`COMMIT_EDITMSG` or `MERGE_MSG` in the current
worktree's Git directory, as for a direct caller passing one file argument) and
forwards it to `pre-commit hook-impl`.

Without `VMAFX_GIT_HOOK_ARG1`, the bridge reads the file from the lefthook
process that started it. A direct `lefthook run commit-msg --no-tty FILE`, as
a landing tool's message judge or an operator's check runs it in a clone, has
no hook shim. On Linux the bridge walks up to four parent processes (lefthook
and the `sh -c` it runs `run:` with) and reads lefthook's arguments from
`/proc/<pid>/cmdline`. Those arguments are NUL-separated data, never shell
source. It accepts only the `lefthook run` flags of v2.1.14 and v2.2.2 and
exactly one file after `commit-msg`, and resolves a relative file against
lefthook's working directory. Any file name works, but the file must be a
regular file and not a symlink. Every refusal exits `2` with
`commit-msg needs the message file` and the reason. Elsewhere (macOS, Git for
Windows) the direct run stops with that error; pass the file to the bridge
instead (`bash scripts/git-hooks/framework-hooks.sh commit-msg FILE` names
`COMMIT_EDITMSG` or `MERGE_MSG` in the Git directory). The same path keeps a
shim installed before `rc:` working on Linux. On other platforms that shim
stops with the error until `lefthook install` or the next hook invocation
resyncs it. `scripts/githooks/tests/test_install.py`
(`direct_commit_msg_run` tests) covers the direct run, including a planted
non-conventional message that must fail.

A checkout that installed only some Lefthook hooks (for
example `lefthook install pre-commit`) has no `.git/hooks/commit-msg` shim, so
Git never calls the bridge and the bridge cannot report it. Run
`lefthook install` (or `lefthook install commit-msg`) once after pulling this
change. `.gitattributes` keeps `hook-args.rc` LF on every platform because
`/bin/sh` reads a carriage return into the exported value, and the bridge
refuses a symlinked message file.
`scripts/githooks/tests/test_commit_msg_hook.py` drives the real `pre-commit`
framework through `framework-hooks.sh commit-msg` with a planted stand-in hook,
offline, refusing a non-conventional subject and passing a conventional one.

The Lefthook job allows 300 seconds for the framework, including its first-run
environment installation. Lefthook fails the job when that time expires.

At `commit-msg`, `.pre-commit-config.yaml` runs `conventional-pre-commit`
`v4.5.0` with `--strict` and the repository's fourteen allowed types (`feat`,
`fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`, `chore`, `revert`,
`port`, `sycl`, `cuda`, `simd`). A refused message exits `1` and prints
`[Bad commit message] >> <message>`,
`Your commit message does not follow Conventional Commits formatting`,
`https://www.conventionalcommits.org/` and
`Use the --verbose arg for more information`
(`conventional_pre_commit/output.py:32-48`). Without `--strict`,
`conventional_pre_commit/hook.py:63-67` accepts autosquash commits
(`amend!`, `fixup!`, `squash!` followed by a space in
`conventional_pre_commit/format.py:10-16,60-69`) and merge commits
(`re.match(r"^merge\b", commit_msg.lower())` in
`conventional_pre_commit/format.py:71-82`). With `--strict`
(`conventional_pre_commit/hook.py:30-33,63-70`), both exemptions are skipped
and every message must satisfy `ConventionalCommit.is_valid()`
(`conventional_pre_commit/format.py:217-238`): a declared `<type>` with
optional `(<scope>)`, `!:` or `:`, a space and non-empty subject, and a blank
line before any body (`conventional_pre_commit/format.py:146-172,204-215`).
`--strict` therefore refuses `fixup!` / `squash!` / `amend!` commits,
undeclared types such as `style:`, subjects without `<type>: <description>`,
multi-line messages missing the blank separator line, and Git's default
`Merge branch ...` (along with `Merge pull request ...`,
`Merge remote-tracking branch ...` and `Merge tag ...`,
`conventional_pre_commit/format.py:74-82`).

Six hooks run at `commit-msg`. Pre-commit uses a hook's `stages` from
`.pre-commit-config.yaml` first, then its manifest `stages`, then the project's
`default_stages: [pre-commit, pre-push, manual]`. Without `default_stages`,
hooks with no configured or manifest stages run at every stage. Besides
`conventional-pre-commit`, the stage runs `check-merge-conflict`,
`mixed-line-ending`, `detect-private-key` and `check-old-org-refs` on the
message file, and `dco-sign-off-commit-msg` checks the message for a
`Signed-off-by` line ([DCO sign-off](dco.md)). `check-merge-conflict`
reports markers only during a merge or rebase. For a CRLF message passed
with `git commit -F`, Git's default cleanup
and `--cleanup=whitespace` strip trailing whitespace, including CR, before
the hook reads the message. If cleanup preserves CR, for example with
`--cleanup=verbatim` or `commit.cleanup = verbatim`, `mixed-line-ending` with
`--fix=lf` rewrites the file Git passed to the hook and fails that invocation.
Git aborts the commit. Retrying with `-F` reads the unchanged source file and
fails again under the same cleanup setting. Convert the source file to LF
first, for example with `sed -i 's/\r$//' <file>`.
`scripts/githooks/tests/test_commit_msg_stage.py` pins the inventory and keeps
`check-adr-status-drift` and `check-source-adr-citations` off `commit-msg`.

Neither history check runs at `commit-msg`, so a squash judge in a depth-1
clone needs no unshallow fetch. Pass the message file after `--`. The file
must exist and hold the message to check. A fresh clone has no
`COMMIT_EDITMSG`, so write one first, for example from the last commit:

```bash
msg_file="$(git rev-parse --git-path COMMIT_EDITMSG)"
git log -1 --format=%B >"$msg_file"
git hook run commit-msg -- "$msg_file"
```

Both checks run at the `default_stages` (`pre-commit`, `pre-push`, `manual`) and
when called directly. There, the drift check refuses every shallow clone
before reading any commits, names the clone and advises running
`git fetch --unshallow` before retrying. The citation check accepts a
cited commit that is present in either kind of clone. If a commit cited by
a retired ADR is absent, the check reads whether the clone is shallow and
looks the commit up once more, so a fetch that lands in between does not
fail the check. If the commit is still absent, the check fails and names
the ADR and the commit. It adds `git fetch --unshallow` advice only for a
shallow clone. Git refuses `--unshallow` in a complete repository.

Push checks include assertion density,
twin drift, mypy, bounded-process regressions, FFmpeg patch replay, PR
deliverables, and MkDocs strict validation. The PR-body check may skip a first
push or draft PR. It also skips the PRs whose deliverables CI's checklist
skips: the machine-generated release PR (ADR-1151) and a strictly
dependency-only bot PR (ADR-1152). For those it asks the same scripts CI asks,
with the PR's author, head ref and changed files
([PR body validator](pr-body-validator.md)). That does not skip the other
checks. Existing framework `.legacy` hooks
continue to run in framework stages.

A selected documentation push requires MkDocs. Missing `mkdocs` blocks the
push with an installation hint; install `docs/requirements.txt` in the
active environment. Direct non-doc invocations skip before requiring the
docs toolchain. The required hosted `Docs` job installs these dependencies
and runs strict validation.
Missing `pre-commit` itself blocks framework hook dispatch with a clear
message; activate the environment used for installation.

### Hook environments install outside the commit's git environment

In a linked worktree, Git exports an absolute `GIT_INDEX_FILE` to hooks.
When the framework (re)installs a `language: node` hook environment, it runs
`npm install -g git+file://<hook repository>` with that variable set, and
npm's checkout writes the hook repository's tree into the worktree's index.
The commit then fails or records the wrong tree. The pre-commit project does
not plan a fix ([pre-commit/pre-commit#3609](https://github.com/pre-commit/pre-commit/issues/3609)).

The `framework-hooks` entries of `lefthook.yml` (`pre-commit`, `commit-msg`
and `pre-push`) therefore run `pre-commit install-hooks` with `GIT_INDEX_FILE`,
`GIT_DIR`, `GIT_WORK_TREE` and `GIT_OBJECT_DIRECTORY` unset before
`run` / `hook-impl`. Those stages then run without `GIT_DIR`, `GIT_WORK_TREE`,
`GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY` and `GIT_ALTERNATE_OBJECT_DIRECTORIES`. They keep
`GIT_INDEX_FILE`, which a partial commit (`git commit <path>`) needs in the
`pre-commit` stage to list its staged files, and `GIT_CONFIG_PARAMETERS`, which
carries the operator's own `git -c` settings. Git exports `GIT_DIR` to every hook, and a hook entry that starts
`git init` or `git config` in a scratch directory with it set writes into this
repository instead: a test fixture set `core.bare=true` in a main checkout that
way. `LefthookBridgeTests.test_framework_runs_without_the_hook_repository_location`
in `scripts/githooks/tests/test_install.py` pins it. A failed
install blocks the commit or push. With a warm cache the extra call takes
well under a second. `python3 scripts/githooks/tests/test_install_hooks_env.py`
reproduces the defect in a throwaway linked worktree with a node hook, and
`make` runs it with the other hook tests; it skips, naming the missing tool,
when `npm` or `pre-commit` is absent.

### Node hooks run on a pinned Node.js release

`default_language_version.node` in `.pre-commit-config.yaml` pins every
`language: node` hook (today `markdownlint-cli2`) to `NODE_VERSION` from
`build-config.env`, the release CI's `setup-node` steps install. Without the
pin, pre-commit on Windows always builds the hook environment at nodeenv's
`latest`, which is the head of the Node.js release index even when that head is
a prerelease; on 2026-10-29 it was `v27.0.0-alpha.0.0.0`, nodeenv 1.11.0 failed
with `ValueError: invalid literal for int() with base 10: '0-alpha'`, and the
`Windows Lefthook Pre-Commit` job on master went red. On Linux and macOS the
framework used whatever `node` the host had instead.

The first hook run on a host now downloads that Node.js release into the
pre-commit cache, whatever `node` is installed. To move the release, change
`NODE_VERSION` and the pre-commit pin together: Renovate moves them in one
pull request alongside the workflow pins (the ADR-3312 pattern);
`python3 scripts/ci/check-workflow-versions.py` refuses a pre-commit pin, a
missing or differing `.node-version` or a `node-version:` workflow input that differs (a major-only input such as `"24"`
must name the same major), and
`python3 -m unittest scripts/ci/tests/test_node_pin_single_source.py` covers the
check.

## Post-commit private-state synchronization

The post-commit state hook resolves both the active worktree and Git's common
directory. In a linked worktree it mirrors the canonical ledgers (`OPEN.md`,
`BACKLOG.md`, `BUGS.md`, `QUESTIONS.md`, `STATE.md`) and their metadata
(`bugs.meta.json`, `questions.meta.json`, which Praetor reads for every bug and
question entry) into a regular ignored `.workingdir`, runs Praetor against the
committing worktree,
and atomically publishes the resulting `STATE.md` to the canonical checkout.
The mirror preserves worktree-local caches and evidence; those directories are
not public documentation and are never copied back.

Synchronization is serialized by a lock in the common Git directory. Lock
contention, missing or non-regular canonical ledgers, a symlinked local state
root, and a missing synchronizer all fail the hook. The lock directory holds
an `owner` file with the holder's process id and the host's boot id (Linux
`boot_id`, macOS `kern.bootsessionuuid`). A lock whose owner ran in an earlier
boot or is no longer running, or one with no owner file that is older than two
minutes (left by an earlier version of the hook), is stale: the next sync takes
it over and prints `state-sync: took over the stale lock ...`. A lock with a
running owner still fails the hook, and the message names the owner. A failed hook therefore
cannot silently record the main checkout's branch on behalf of an agent
worktree. See [ADR-1280](../adr/1280-worktree-state-sync.md) and its
[research digest](../research/1280-worktree-state-sync.md).

Run the helper directly from the checkout whose identity should be recorded:

```bash
scripts/githooks/state-sync.sh
```

## Python push scope

The `mypy-local` hook implements the touched-file rule in
[agent hard rule 10](agent-hard-rules.md): every added, copied, modified,
renamed or type-changed `*.py` path under `ai/` and `scripts/` in
`git diff origin/master...HEAD` is checked. Deleted paths are omitted.
The strict settings in `pyproject.toml` still apply. Fetch `origin/master`
before validating a rebased branch; a missing merge base blocks the push.

The hook runs once on every push and derives this complete set itself.
Pre-commit's old-remote-tip/new-tip file list can include unrelated changes
from master and omit an unchanged branch-owned file whose imports changed
after a rebase. Neither omission may narrow the check. This does not expand
the explicit file policy to other Python packages or unchanged master files.
Mypy's normal import checking still applies to the selected sources.

### What makes the hook fail

The hook reports only findings the branch introduces
([ADR-1261](../adr/1261-mypy-pre-push-delta-gate.md)). It checks the selected
files, then checks the same files again as they are at the merge base in a
disposable worktree, and lists what is new. Line numbers are left out of the
comparison, so inserting a line above an existing finding does not make it
look new. The output ends with a count of the findings that were inherited and
therefore not reported.

Two consequences worth knowing:

- A file that already fails still fails for its own reasons, and you may edit
  it. A finding it did not have is reported, and so is one more copy of a
  finding it already had; the copies that were already there are not.
- A non-zero exit with nothing to attribute to a file is treated as mypy
  breaking, and blocks the push.

The delta keeps inherited debt from blocking unrelated changes. The required
hosted `Python Lint` job and the local hook both run this same gate; neither
uses a separate whole-tree exception list. Pull requests compare with the
fetched `origin/master`, while a master push supplies the event's exact prior
commit through `VMAFX_MYPY_BASE_REF`, so post-merge CI checks the Python paths
that actually landed rather than comparing `HEAD` with itself.

Both blocking callers pass `--no-site-packages` and
`--disable-error-code=import-not-found`. Its result therefore does not depend
on arbitrary PEP 561 packages in the active environment. Selected repository
sources, repository imports that resolve, and standard-library types are still
checked. The hosted job installs the same hash-locked mypy toolchain from
`requirements/locks/mypy.txt`; it does not install or run the training stack.
This isolation prevents a newer ambient stub from changing the gate or crashing
it before any attributable finding is emitted.

Files under `ai/src/` are checked in a separate run with
`--explicit-package-bases`. That directory is a `mypy_path` base, so without
the flag mypy sees each file under two module names and refuses the run
outright.

Run the same check manually from the repository root:

```bash
python3 scripts/git-hooks/pre-push-mypy.py
```

CI may select an explicit comparison authority without changing the local
default:

```bash
VMAFX_MYPY_BASE_REF=<previous-commit> \
  python3 scripts/git-hooks/pre-push-mypy.py
```

The checked-out HEAD must match the outgoing commit supplied by pre-commit;
push a different branch from its own checkout. Missing Git, mypy or selected
files blocks validation. Internal symlinks retain their Git filename for
selection and checking; their target must resolve to an existing regular file
inside the checkout. External, dangling, looping or directory targets fail.
The command always derives its own scope; filename arguments do not narrow it.

## Copyright and SPDX hook, and the declared exception list

`check-copyright` runs `scripts/ci/check-copyright.sh` on every tracked file whose
extension is `c h cpp cxx cc hpp hxx cu cuh hip metal mm go py pyx rs sh`
(pre-commit's `types_or` cannot select `.hip` or `.metal`, so the hook uses one
`files:` regex; keep it equal to the script's `case` lists). It requires:

| Rule | Files | Needs, in the first 40 lines |
| --- | --- | --- |
| ADR-0105 | `c h cpp cxx cc hpp hxx cu cuh hip mm metal` | a `Copyright` line |
| ADR-1250 | every extension above | an SPDX licence identifier line |

The hook excludes one thing, `scripts/ci/exact_twins.d/` (parity-gate data
fragments that only borrow the `.hip` extension). A file that cannot meet a rule
is not skipped by path: it is named in the **declared exception list**,
`.config/lint-exceptions.d/<rule>.toml`, where `<rule>` is `spdx` or
`copyright`. One entry is one tracked file with a reason and an expiry:

```toml
[[exception]]
path = "core/src/interop/pelorus_version.c"   # one tracked file, never a pattern
reason = "Read-only mirror of vidiko/pelorus (ADR-1113); ..."
expires = 2026-12-31
```

An entry stops holding on its `expires` date: the file is read again and the hook
fails on it, and `check-lint-exceptions` (always run, also in CI's
`pre-commit run --all-files`) names the entry. It also fails on a missing field, a
rule that differs from the file name, a path that is a pattern or not tracked, a
duplicate, and an expiry more than 400 days out. A rule has one entry per file;
`hosted-runner-label` has one per job of a workflow file (key `job`), so there the
same file and job twice is the duplicate. Fix the file when you can; renew an entry
only with its reason still true.

```bash
python3 scripts/ci/lint_exceptions.py check
pre-commit run check-copyright --all-files
```

Two entries of the list are not file standards: `scorecard-code-review` and
`scorecard-branch-protection` ([ADR-2126](../adr/2126-scorecard-single-maintainer-exceptions.md))
declare the single-maintainer gaps that OpenSSF Scorecard reports (alerts 1 and
1054). Their path is the file that owns the policy, and the code-scanning
dismissal cites the entry.

The `dependency-advisory` entries are not file standards either: each names the lock file of an open
Dependabot alert that no reachable version of the dependency fixes, with the reason the vulnerable code path is not reached and a short expiry. The alert stays open; the
entry is deleted when the update that closes it lands.

Entries today: ten files of the Pelorus mirror (`spdx`, until the line exists in
Pelorus and the mirror is re-vendored), two praetor-managed files (`spdx`) and
eight third-party MEX sources of the Netflix MATLAB harness (`copyright`).

The `codeql-include-non-header` entries are not file standards: they name the two tests that compile a
device source (the CUDA / HIP decouple header, the Metal kernels) for the host, where CodeQL's
`cpp/include-non-header` finding is the test's purpose. The dismissal of its code-scanning alerts cites the entry.

## GitHub Actions workflow validation

The `actionlint` hook checks GitHub Actions workflows whenever staged changes
include YAML files under `.github/workflows/`. It installs actionlint `v1.7.12`
and ShellCheck `0.11.0` from PyPI using `actionlint-py==1.7.12.25` and
`shellcheck-py==0.11.0.1`. The actionlint settings live in `.github/actionlint.yaml`.

To check all workflows:

```bash
pre-commit run actionlint --all-files
```

Both the hook and `make lint-actions` run actionlint through
`scripts/ci/run_actionlint.py`. The wrapper reads the ShellCheck pin from
`.pre-commit-config.yaml`, passes `-shellcheck=<path>` to actionlint, refuses
caller `-shellcheck` and `--shellcheck` flags with exit 2, and exits 2 for a
version other than the pin or 127 if ShellCheck is missing. For local runs, set
`SHELLCHECK_BIN` to a ShellCheck `0.11.0` executable or run
`pip install shellcheck-py==0.11.0.1` in your active Python environment.

The wrapper gives actionlint 90 seconds by default (`ACTIONLINT_TIMEOUT_S`).
actionlint v1.7.12 writes the script of a `run:` block to shellcheck's
stdin pipe before it starts shellcheck, so it hangs when the script is larger
than the pipe, and the kernel shrinks the pipes of a user who holds more than
`fs.pipe-user-pages-soft` pages in total (many builds and agents at once). A
hang now ends with exit 124 and a message that names the pipe capacity and a
file with the goroutine dump (`SIGQUIT` at the deadline, sent to actionlint only, with
the default disposition restored first so a hook started as a background job still gets
its dump; `ACTIONLINT_DUMP_DIR` chooses the directory, the temporary directory by
default); it is a failure, never a pass. Find the process that holds the pipes
(`ls -l /proc/*/fd | grep -c pipe`) and run again. The defect is upstream
(rhysd/actionlint#702).
See [ADR-2199](../adr/2199-actionlint-bounded-run.md) for the timeout design.

To validate workflows, composite actions and hosted runner labels across the
repository without pre-commit, run:

```bash
make lint-actions
```

### Composite actions

actionlint reads workflow files only; given an `action.yml` it fails with
`"jobs" section is missing`. The composite actions under `.github/actions/*/`
get their own two checks, run by the same pre-commit job in CI:

| Hook | Reads | Checks |
| --- | --- | --- |
| `check-github-actions` ([check-jsonschema](https://github.com/python-jsonschema/check-jsonschema) `0.38.2`) | `.github/actions/*/action.yml` | The GitHub action manifest schema |
| `check-composite-actions` (`scripts/ci/check_composite_actions.py`) | every manifest under `.github/actions/` | `runs.using: composite`, a `description` on every input, one of `run` or `uses` per step, a `shell` on every `run` step; every `bash` and `sh` `run:` block goes through shellcheck with each `${{ ... }}` replaced by a placeholder and the same ignore list actionlint uses for a workflow block (`SC1091`, `SC2194`, `SC2050`, `SC2153`, `SC2154`, `SC2157`, `SC2043`) |

The composite checker uses the same ShellCheck pin and exits 2 if ShellCheck
is missing or its version differs from the pin.
A step in another shell (`pwsh`, `cmd`, `python`) is printed as skipped with the
reason `no checker for this shell`; the repository has none today.
`test-check-composite-actions` keeps positive, negative and boundary cases for the
script (an unquoted variable, a missing `shell`, a missing input description, a
non-composite action, an unreadable manifest and an empty `.github/actions/`
each fail). Run the script alone with:

```bash
python3 scripts/ci/check_composite_actions.py
```

### Hosted runner labels

actionlint accepts every label GitHub knows, so it cannot say which hosted Linux
image a job should name. `check-hosted-runner-labels`
(`scripts/ci/check_hosted_runner_labels.py`) holds the rule of
[ADR-3251](../adr/3251-hosted-runner-label-explicit.md):

| Label a workflow names | Result |
| --- | --- |
| `ubuntu-26.04`, `ubuntu-26.04-arm` | accepted |
| `ubuntu-latest`, its larger-runner forms (`ubuntu-latest-4-cores`), `ubuntu-slim` | refused everywhere: the label carries no version, so the image under the job changes on a date GitHub picks |
| another versioned image (`ubuntu-24.04`) | refused, unless the job is a listed compatibility target or has a dated fallback |

The check parses every file of `.github/workflows/` and reads every string of
it, not only `runs-on`: a matrix value, the fallback of an expression, the
matrix a job prints as JSON for a later job and an input handed to a reusable
workflow all spell a label. Each label is attributed to the job that holds it;
text outside `jobs` is reported under the job name `(workflow)`. YAML comments
and comment lines inside a `run:` block are not read, and neither are names
that only contain a label, such as the container image `dev-ubuntu-26.04`.

A compatibility target is a job whose subject is the older image. The script
lists them in `COMPATIBILITY_TARGETS` with the record that says why; today that
is one job, `verify-native-artifacts` in `supply-chain.yml`
([ADR-1354](../adr/1354-native-bundle-release-track.md)). The check also fails
when a listed job stops naming its image, so the list cannot go stale.

A dated fallback is for a job that fails on the current image and needs time.
Declare it in `.config/lint-exceptions.d/hosted-runner-label.toml`, the
[declared exception list](#copyright-and-spdx-hook-and-the-declared-exception-list)
with two more keys:

```toml
[[exception]]
path = ".github/workflows/example.yml"
job = "build"
label = "ubuntu-24.04"
reason = "what fails on ubuntu-26.04, and the issue that tracks it"
expires = 2026-12-01
```

The end date is at most 90 days out and still holds on the day itself. An entry
fails the check when it has expired, when its job no longer names the label,
when it names a floating label, or when a key is missing. The list takes one
entry per job, so two jobs of one workflow file can each carry a fallback; the
same file and job twice is refused as a duplicate. No job carries one today, so the file does not exist; see
[Hosted Linux image](ci-runners.md#hosted-linux-image).

`test-check-hosted-runner-labels` keeps positive, negative and boundary cases
for the script: a floating label as a literal, a matrix value, an expression
fallback, a printed matrix and text outside `jobs`; an older image without a
declaration; an expired, stale or malformed fallback; two fallbacks in one
workflow, and the same workflow with one of them removed; an unreadable workflow;
the read bounds (512 workflows, 256 entries, 200 000 nodes per job), each of
which is a finding and never a silent cut. Run the script alone with:

```bash
python3 scripts/ci/check_hosted_runner_labels.py
```

## Existing hooks and migration

The installer recognizes its own dispatchers, unmodified framework
hooks, and the repository's historical source symlinks, including links
into deleted `.claude/worktrees/` directories. It retains replaced
managed hooks in uniquely named `HOOK.vmafx-backup-*` files. Repeating an
unchanged installation makes no new backups.

Unknown regular hooks and symlinks cause installation to stop before
changing any hook. Review the reported paths and relocate or integrate
your custom hook explicitly before retrying. Existing backups are never
overwritten. Merely fetching the fix does not repair an already dangling
symlink: rerun `make install-hooks` from a checkout containing the fix.

Dispatch uses each active worktree's checked-out configuration. Installing
from an updated worktree repairs hook lifetime everywhere, but an older
branch does not acquire newly registered checks until its source config
is updated. In particular, older configs still lack the MkDocs push entry.

For inspection without installing:

```bash
git config --show-origin --get core.hooksPath
git rev-parse --path-format=absolute --git-path hooks
```

## clang-format reads `.hip` and `.metal`

The `clang-format` hook (pin `v23.1.2`, `.clang-format` at the root) reads C, C++
and CUDA by file type and HIP and Metal by extension: pre-commit's `types_or`
has no tag for either, so a second entry, `clang-format-hip-metal`, selects
`\.(hip|metal)$`. Both entries go through `scripts/ci/pelorus_mirror.py`, so the
Pelorus mirror stays exempt. The one exclusion is `scripts/ci/exact_twins.d/`:
those `*.hip` files are parity-gate data fragments ([ADR-1428](../adr/1428-exact-twins-fragments.md))
that only borrow the extension.

| Reader | Files |
| --- | --- |
| hook `clang-format` | C, C++, CUDA by type |
| hook `clang-format-hip-metal` | `*.hip`, `*.metal` |
| `make format`, `make format-check` | `CLANG_FORMAT_FILES` in the `Makefile`: `*.c *.h *.cpp *.hpp *.cu *.cuh *.hip *.metal`, minus the fragments and the mirror |
| native hook (`VMAFX_NATIVE_HOOKS=1`) | the same extensions, staged files |

```bash
pre-commit run clang-format clang-format-hip-metal --all-files
make format-check
```

Formatting a kernel moves line breaks only. For a `.hip` file, prove it with the
device assembly (`hipcc -S --cuda-device-only --offload-arch=gfx1036 ...`, the
random `__hip_cuid_*` symbol masked) before and after; for a `.metal` file, which
only builds on macOS, compare the files with all whitespace removed.
`test_clang_format_scope.py` keeps the selection, the Makefile list and the native
regex in step.

## Native formatting option

```bash
VMAFX_NATIVE_HOOKS=1 make install-hooks  # opt in
make install-hooks                      # restore the default
```

Native mode preserves the formatter-only choice in
[ADR-0924](../adr/0924-native-pre-commit-hooks.md). It runs installed
`ruff check --fix`, `clang-format -i`, and `shfmt -w` on matching staged
paths and restages files changed by formatters. It does not hand a declared
shfmt exception to shfmt (see
[shfmt reads every shell file](#shfmt-reads-every-shell-file)). Missing
formatters print a notice. Its pre-commit stage does not run the framework's security,
metadata, or agent-drift checks; use the default for those local checks.
Commit-message validation and push checks still use the framework in
both modes. CI uses the full framework configuration.

The native formatter reads working-tree files and restages the whole file
when it changes one. Use the framework path for partially staged files to
preserve the unstaged portion through the framework's stash/restore flow.

## black and ruff read every Python file

The `black` (pin `26.10.0`) and `ruff-check` (pin `v0.16.10`) hooks select files by
type, `python` and `pyi`, with no path filter: every tracked `.py`, `.pyi` and
extensionless Python script is read, wherever it lives (`python/`, `compat/`,
`core/test/`, `mcp-server/`, `dev-llm/`, `testdata/`, `.config/`, ...). The only
files left out are the **declared exceptions**,
`.config/lint-exceptions.d/black.toml` and `.config/lint-exceptions.d/ruff.toml`:
one tracked file per entry, with a reason and an expiry (format and rules:
`scripts/ci/lint_exceptions.py`). Today these are the praetor-managed
`tools/figures/mkdocs_hook.py` (ruff only: `praetorctl audit` compares it with
praetor's own bytes, praetor ships it black-formatted since the pin
`3a766f2d56ad`, and its two lazy imports still fail this repository's
`PLC0415`) and five HISS scanner fixtures that are a defect by design.
`.config/agent/hooks/block_evasion.py` is no longer listed: since the pin
`9bf502ec6ce5` it passes both tools as praetor ships it.

The hook `exclude` regexes, the `extend-exclude` of `pyproject.toml` and the list
name the same files; `test-python-format-scope` (always run) fails when they
differ, when a listed file no longer fails its tool (a stale entry), or when an
entry is past its expiry. `make lint-py`, `make format` and `make format-check`
run `ruff check .` and `black .`, which read the same `extend-exclude`; the native
pre-commit hook runs `ruff check --force-exclude` on every staged Python file.

```bash
pre-commit run black ruff-check --all-files
make lint-py
```

## shfmt reads every shell file

The `shfmt-src` hook has no path filter: it reads every tracked shell file
but the **declared exceptions** in `.config/lint-exceptions.d/shfmt.toml`,
one tracked file per entry with a reason and an expiry. Today that is one
file, praetor's Python launcher `.config/lefthook/python.sh`. `praetorctl adopt`
refreshes it at a pin move only while it is praetor's own text, so a
formatter must not rewrite it
([tekmora/praetor#1441](https://github.com/tekmora/praetor/issues/1441)).
The hook launcher `.config/lefthook/engine.sh` is shfmt-clean since engine
train `32a35c8fb947` and is formatted like every other file.

Three places skip the listed files: the `exclude` of the hook, the
`SHFMT_FILES` list that `make format` and `make format-check` share, and the
shell branch of the native hook. `test-shfmt-scope` (always run) fails when
one of them differs from the list, when an entry is incomplete, untracked or
past its expiry, when a listed file is shfmt-clean again (a stale entry), or
when another shell file falls out of scope.

```bash
python3 scripts/ci/tests/test_shfmt_scope.py
bash scripts/ci/tests/test-native-pre-commit.sh
```

## Merge-base delta checks (`flawfinder-new`, `bandit-new`, `windows-c-syntax-new`)

Three hook trios compare changed sources against their merge-base copy through
`scripts/lib/new_scanner_findings.py`. Flawfinder and Bandit block on new
findings. The Windows C hooks only report them. All three push hooks run
`--outgoing` unconditionally at `pre-push` (`pass_filenames: false`,
`always_run: true`).

- `flawfinder-new`, `flawfinder-new-push` and `test-flawfinder-new` run
  `scripts/ci/check_flawfinder_new.py` on changed C/C++ sources.
- `bandit-new`, `bandit-new-push` and `test-bandit-new` run
  `scripts/ci/check_bandit_new.py` against `bandit.yml` on Python sources.
- `windows-c-syntax-new` and `windows-c-syntax-new-push` run
  `scripts/ci/check_windows_c_syntax_new.py`
  with pinned `zig cc` (`ziglang==0.17.1`, `-target x86_64-windows-gnu
  -Wall -Wextra` in the C mode `core/meson.build` selects, today `c23`)
  on changed `core/**/*.c` files compiled by the
  Windows build (`_WIN32` tokens or `host_machine.system() == 'windows'`
  blocks in `meson.build`), using Meson's include directories and a stand-in
  `config.h`. The local reader can miss target-specific defines, so findings
  are advisory. Both hooks show new diagnostics even when the check exits 0.
  With `--strict`, the script exits 1 on new findings. Check faults, a crashed
  compiler included, exit 2 in either mode. A `not checked: <file>: <error>`
  line means that a fatal error, such as a missing header, stopped the compiler:
  the rest of that file was not checked. If the merge base has the same fatal
  error, `--strict` exits 0 all the same. Without the `ziglang` package the
  script uses a `zig` from `PATH` and says that its version is not pinned.
  A change that touches only headers selects no source, so the check reports
  0 files; Windows CI covers that case.
  Windows CI remains blocking. Issue 3854 will make the local check blocking
  when Meson introspection replaces the reader.
  The `test-windows-c-syntax-new` hook and the Tooling Tests job run the
  compiler-backed tests with the same `ziglang` pin.

## Regression checks

```bash
python3 scripts/githooks/tests/test_install.py
python3 scripts/githooks/tests/test_commit_msg_hook.py
python3 scripts/git-hooks/test-pre-push-mypy.py
python3 -m unittest scripts.lib.test_safe_subprocess \
  scripts.ci.tests.test_agent_eligibility_precheck
```

This runs real Git commits and pushes to disposable local repositories.
It tests installer-worktree deletion, failed commit/message/push gates,
first-push and draft documentation failures, custom-hook refusal,
framework migration, legacy hooks, native mode, and the rebase guard.
The required `Pre-Commit` CI job runs the same fixture before the normal
file checks. `make lint-sh` also runs it.

The mypy fixture exercises a real rebase and the installed pre-commit
framework, including an empty outgoing file list, type changes, safe and
unsafe symlinks, ref mismatches and missing prerequisites. Its registered
pre-commit/pre-push check also runs in required `Pre-Commit` CI.

See [ADR-1241](../adr/1241-worktree-hook-dispatch.md) and the
[research digest](../research/1241-worktree-hook-dispatch.md).

## Disposable Git fixture safety

Git exports repository and index variables to hooks. Changing directory or
using `git -C` does not override them, so a test that creates a temporary
repository must clear inherited `GIT_*` before its first Git command and
disable caller system/global Git configuration. The FFmpeg replay/smoke,
dependency-classifier, Level Zero and agent-cleanup fixtures use this isolation
for setup and assertions as well as the operation under test.

Run their caller-preservation regression with:

```bash
python3 scripts/ci/test_git_fixture_isolation.py
```

It creates fake caller repositories with committed, staged and unstaged work,
then runs each fixture with `GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE`,
`GIT_INDEX_FILE` and `GIT_CONFIG_PARAMETERS` individually and together.
Every fixture must succeed without changing any caller metadata or files.
A second regression invokes a real Git hook from a disposable linked worktree.
Git supplies `GIT_DIR` itself; the old unisolated `git init` control changes
the fake caller's shared `core.bare`, while the current Level Zero test must
preserve both worktrees and all shared Git metadata byte for byte. This tests
the hook environment even when the invoking shell has no Git variables.

### Fixture identity and hook environments

A git hook runs with `GIT_DIR` and `GIT_INDEX_FILE` exported. A test that runs
`git init`, `git config user.email t@t` or `git commit` in a scratch directory then
acts on the repository that is running the hook: the identity lands in the shared
`.git/config` (every linked worktree reads it), and commits and index entries land
in the caller's history. On 2026-10-08 four commits on `master` were created with the
committer `t@t` this way; history on `master` is not rewritten. The same path put
`core.bare = true` into the shared config on 2026-10-10, which made the main checkout
refuse every work-tree command. Rules for a script that runs git on a repository
other than the caller's (a scratch repository, a clone into a temporary directory):

- Shell: `source` `scripts/lib/clean-git-env.sh` after `set -euo pipefail`. It drops every `GIT_*`
  variable, ignores global and system configuration and sets `GIT_AUTHOR_*` /
  `GIT_COMMITTER_*`. Python and Node fixtures build the same environment (no `GIT_*`
  from the caller, `GIT_CONFIG_GLOBAL=/dev/null`, plus
  `GIT_CONFIG_SYSTEM=/dev/null` or `GIT_CONFIG_NOSYSTEM=1`).
- A script that is not a fixture but clones or initialises a repository elsewhere
  sources `scripts/lib/drop-git-env.sh`: it unsets every `GIT_*` variable and changes
  nothing else, so the user's proxy and credential configuration still apply.
- Never write an identity into a config (`git config user.email`). Use the environment
  variables above, or `git -c user.name=... -c user.email=... commit` per command.
- `python3 scripts/ci/test_git_fixture_isolation.py` enforces this with three checks,
  because each one misses what another catches:
  - **Identity rule.** It rejects a `git config user.*` write in any tracked script. The
    one named, expiring exception is the test itself, which holds the planted writes
    that prove the rule.
  - **Isolation rule.** A tracked script (`.sh`, `.py`, `.mjs`, `.go`, `.rs`, `.mk`,
    `Makefile`) that runs `git init` or `git clone`, or that writes any config key
    (`core.bare`, `uploadpack.*`, ...), must drop the caller's variables in the same
    file: one of the two shell helpers, or an environment built without keys that
    start with `GIT_`. This is the check for a pytest-only test and for a script that
    is not a test. A file isolated in a way the check cannot see is named in
    `ISOLATION_EXCEPTIONS` with its reason (excusing only the `GIT_*` drop
    marker, never Python fixture configuration barriers); the list expires.
    The code scan also recognizes helper names with an underscore before `git`,
    including `self._git("init")`, `self.run_git("init", "-q")` and
    `run_git(["clone", url])`. Read-only calls such as `self._git("status")`
    and unrelated names such as `digit("init")` do not trigger the rule:
    `git` must start at a word boundary or immediately follow an underscore.
    Python files are parsed with `ast.parse()`: markers must be executable
    calls (`startswith` on a `GIT_` prefix or `clean_git_environment` /
    `git_environment`), and every comprehension or `filter(...)` call over
    `os.environ`, `os.environ.copy()` or `dict(os.environ)` (plus `.items()` /
    `.keys()`) must use a single generator and single `if` clause (or
    single-argument `lambda`) with only `not name.startswith("GIT_")` or a
    tuple starting with `GIT_`. Callback predicates, extra generators or
    clauses, and non-literal prefixes fail closed with the path, line and
    source segment, even when another filter in the file is correct. Selection
    of planted `GIT_CONFIG_KEY_*` values remains valid.
    Python fixture files must explicitly assign the global and system
    configuration keys above via executable AST forms (`dict` literals,
    `dict(...)` / `.update(...)` positional mapping or keyword arguments, or
    subscript assignments), and `**os.environ` (or a copy) unpacked after a
    barrier key in the same mapping display or call (including positional
    mapping arguments) is refused: existing test-script names, files beneath
    `tests/`, and Python basenames containing `fixture` are covered. Comments,
    docstrings, string literals and `setdefault` do not count. Product files
    remain outside this configuration check. Shell, Node and Go retain regex
    marker checks; separate-statement Python imperative mutation (including
    after copying `os.environ`) and Node/Go filter re-admission stay documented
    known gaps with `Known gap:` replay tests.
  - **Sentinel run.** Every scratch-repository test script that runs on its own is
    executed under a sentinel `GIT_DIR` and fails when the sentinel's config, index,
    refs or objects change. Planted scripts that write an identity, `core.bare` or
    `uploadpack.*`, or that clone, prove the sentinel sees each of them. A nonzero
    exit also fails unless `SENTINEL_EXPECTED_FAILURES` declares the script with a
    reason and its exact failing tests. For an unexpected nonzero exit, the report
    lists up to ten failing test names from unittest. A declared script that exits zero, crashes
    before unittest runs, or fails different tests is reported. The commit hook runs
    in a pre-commit Python environment pinned to the tooling-tests lock versions of
    flawfinder, identify, PyYAML, pre-commit and pytest-timeout, plus every package
    the lock installs for them, so the scripts it runs find their imports; a test
    derives that set from the lock's `# via` lines and keeps the pins in step.

  The whole gate takes about four minutes. The hook `git-fixture-isolation-static`
  runs the identity and isolation checks alone on every changed script. The
  existing isolation test also replays the Python filter and configuration
  checks, including a temporary fixture copy that fails after re-admission
  is planted and passes after restoration ([ADR-3535](../adr/3535-fixture-git-config-isolation.md)).

  The sentinel run is four tests (`test_sentinel_shard_*`), because the tooling
  suite stops any single test after 300 s and a hosted runner needed more than
  that for all scripts at once. The measured slow scripts are named in
  `SLOW_SHARDS`; every other script lands in a rest shard by its position in the
  sorted list, so a new script is always covered, and a test fails when a script
  is in no shard or in two. One shard carries its own limit of 900 s: its single
  script, `test-default-model-single-source.sh`, took 396 s on a hosted runner.

Only temporary caller paths are injected. The local pre-commit/pre-push hook
runs when its inputs change. Required `Pre-Commit` CI also runs the regression.

## Old organisation references

`check-old-org-refs` rejects obsolete GitHub and GHCR organisation references
after the moves to vidiko, plurano and tekmora. It checks scheme-less and
URL-encoded links, owner settings, and image names in workflow YAML. Published
Go module and import paths remain valid. Run the full tracked-file check with
`python3 -B scripts/ci/check-old-org-refs.py`. The scanner reports tracked text
above its 8 MiB read limit.

The permanent path allow-list preserves committed historical records: numbered
ADRs and their numbered index fragments, research and its digest baseline,
rebase notes, release candidate records, changelog fragments, the changelog and
its archives. Permanent line exceptions keep release candidate verification
commands, signing provenance, licence records, source offers and dated state
ledger rows that name pre-move images. Inline exceptions use the marker defined as
`INLINE_MARKER` in `scripts/ci/check-old-org-refs.py`. The scanner honours
that marker only in the paths listed by `MARKER_RULE` in the same module,
through 2027-04-21, and refuses it anywhere else.

Each dated exception carries its own MEL category, entry date and trigger in
`scripts/ci/check-old-org-refs.py`. Category C lasts 10 days and category D 120
days. A dated rule without its own window fails the tests, and a rule that
names no expiry at all does not load. After its expiry the check reports the
references with the reason. The rules entered on 2026-12-22 are:

| References | Category, expiry | Removed when |
| --- | --- | --- |
| Vendored Pelorus files, their interoperability guide and its inline markers | D, 2027-04-21 | Pelorus is re-vendored from vidiko/pelorus |
| `lua/standards.lua` and the two `tools/markdownlint` package files | D, 2027-04-21 | Praetor, which renders them, uses the new names |

The tester guide's pre-move signing identity uses a MEL category D exception
from 2026-11-20 through 2027-03-20. It goes when the guide stops covering images
published before the move.

Set `OLD_ORG_REFS_TODAY` to an ISO date to inspect expiry behavior.

## Topic-page co-changed test check

`check-agents-cochange` (`scripts/docs/agents_cochange_check.py`) runs at
`pre-commit` and `pre-push` whenever an `AGENTS.d/*.md` page or a test file
matching `test_*.py`, `test-*.sh` or `*_test.go` is selected. For every
non-underscore `AGENTS.d/<slug>.md` topic page, it checks whether any changed
test file not covered by the page's `paths:` (exact entry or `fnmatch` glob)
names an explicit `paths:` entry of that page that is also in the change. A
missing entry exits `1`, naming the test, the governed path and the page, and
prints the `python3 scripts/docs/agents_index.py --write <directory>` command
that refreshes the generated index
([Agents index and topic pages](agents-index.md#co-changed-test-check)).

When `PRE_COMMIT_FROM_REF` and `PRE_COMMIT_TO_REF` are exported (`--from-ref` /
`--to-ref` pull-request runs and `pre-push`), the script reads
`git diff --name-only --diff-filter=ACMR FROM...TO` and inspects blobs at
`PRE_COMMIT_TO_REF`; otherwise it inspects staged `ACMR` paths from
`git diff --cached`. During a merge it keeps only the staged paths that also
differ from every `MERGE_HEAD` commit (the resolution set `pre-commit` selects).
A ref range keeps only the paths that also differ from the default branch
(`origin/HEAD`, else `origin/master`), so a pushed `master` merge does not count
what `master` brought.
On an empty change set (such as `pre-commit run
--all-files` on `master` pushes and merge groups), it prints a one-line note
that pull-request runs cover co-changed tests and exits `0`. Git failures,
malformed front matter, and inputs exceeding `MAX_PAGES`, `MAX_PAGE_ENTRIES`,
`MAX_CHANGED_FILES` or `MAX_FILE_BYTES` fail closed on `stderr` with exit `2`.

`test-agents-cochange` (`scripts/docs/tests/test_agents_cochange_check.py`)
runs at `pre-commit` and `pre-push` when the script, `agents_index.py`, its
tests or `.pre-commit-config.yaml` change, covering positive, negative and
boundary cases in isolated temporary Git repositories. Run the check directly
with:

```bash
python3 scripts/docs/agents_cochange_check.py
```
