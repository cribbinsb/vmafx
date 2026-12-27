<!-- GENERATED (`make docs-fragments-write`); do not hand-edit. -->
# Agent notes — `.github/` (workflows + templates)

Generated index. Match touched paths against `Touching`; read each matching
page first (none -> skip). Text above table binds every file. `Touching`
relative; leading `/` = repo root. New invariant -> `AGENTS.d/` page
([how](../docs/development/agents-index.md)).

Parent: [../AGENTS.md](../AGENTS.md).

This directory holds GitHub-facing config: Actions workflows, issue /
PR templates, CODEOWNERS file. Everything here is fork-local.
Netflix/vmaf upstream has its own `.github/` that rarely overlaps
path-wise. Conflicts on merge tend to be rare but high-impact
when they happen (silently-broken workflow is less visible than
broken `.c` file).

## Invariants a reviewer or sync must preserve

## Topic pages

| Touching | Read first | Invariant |
| --- | --- | --- |
| `workflows/*.yml` | [action-sha-pins](AGENTS.d/action-sha-pins.md) | Every uses directive in workflows must reference 40-character commit SHA with version comment; no floating tags. |
| `workflows/*.yml`, `actions/*/action.yml` | [apt-refresh](AGENTS.d/apt-refresh.md) | Hosted-runner apt refresh runs only through scripts/ci/apt-install-cached.sh refresh\|install. |
| `/scripts/ci/tests/test_plan_ci_impact_action.py`, `/scripts/ci/tests/test_ci_impact.py`, `workflows/tests-and-quality-gates.yml`, `workflows/lint-and-format.yml`, `/scripts/ci/test_self_hosted_runner_workflow_contract.py`, `/core/test/test_meson_secret_env_sanitization.py` | [arc-fork-guard](AGENTS.d/arc-fork-guard.md) | Every runs-on naming arc-runners carries the head-repo guard before the label; fork PRs and merge groups stay hosted. |
| `/scripts/ci/tests/test_ci_impact.py`, `workflows/libvmaf-build-matrix.yml`, `workflows/build.yml`, `/core/test/test_meson_secret_env_sanitization.py` | [build-matrix-record](AGENTS.d/build-matrix-record.md) | Matrix lanes governed by ADR-1259; experimental lanes advisory; pass -Db_lto=false on hosted icpx/SYCL builds. |
| `workflows/docker-publish-production.yml`, `workflows/docker-publish-operator-node.yml`, `workflows/release-image.yml`, `workflows/supply-chain.yml`, `/scripts/release/tests/test_distribution.py`, `/scripts/ci/tests/test_pr_time_verify_workflows.py`, `/scripts/release/tests/test-docker-publish-source-binding.sh`, `/scripts/release/tests/test-publication-environment-binding.sh` | [container-signing](AGENTS.d/container-signing.md) | Every container image dual-signed with cosign and attest-build-provenance; SBOM attached; smoke verifies cosign. |
| `/scripts/ci/tests/test_plan_ci_impact_action.py`, `/scripts/ci/tests/test_ci_impact.py`, `workflows/tests-and-quality-gates.yml`, `/scripts/ci/write_cppcheck_posix_model.py`, `/core/test/test_meson_secret_env_sanitization.py` | [cppcheck-posix-model](AGENTS.d/cppcheck-posix-model.md) | Derive cppcheck-posix-vmafx.cfg before analysis; do not pass bare --library=posix; verify null condition control. |
| `workflows/dev-container-publish.yml`, `/scripts/ci/require-private-ghcr-package.sh`, `/scripts/ci/tests/test_require_private_ghcr_package.py` | [dev-image-private-guard](AGENTS.d/dev-image-private-guard.md) | Dev image pushed only when GHCR says `private`; guard step first, unconditional, fail closed. |
| `workflows/ffmpeg-integration.yml`, `workflows/ffmpeg-patch-stack.yml`, `/ffmpeg-patches/series.txt` | [ffmpeg-diagnostics](AGENTS.d/ffmpeg-diagnostics.md) | FFmpeg builds configure with --fatal-warnings and fail on diagnostics; exact git apply without fuzzy patch. |
| `workflows/go-ci.yml`, `/scripts/ci/test_go_workflow_contract.py` | [go-validation](AGENTS.d/go-validation.md) | go vet + go test required; go fix -diff first step; non-draft trigger with documentation-only bypass. |
| `/scripts/ci/test_e2e_runtime_contract.py`, `workflows/build.yml`, `workflows/helm-chart.yml`, `workflows/e2e-k8s.yml`, `/core/test/test_meson_secret_env_sanitization.py` | [helm-and-e2e](AGENTS.d/helm-and-e2e.md) | ORT/Helm version+SHA together; E2E targets; kuttl outcome checked; downloads bounded; diagnostics not silenced. |
| `workflows/*.yml`, `actionlint.yaml`, `/scripts/ci/check_hosted_runner_labels.py`, `/scripts/ci/tests/test_hosted_runner_labels.py` | [hosted-runner-labels](AGENTS.d/hosted-runner-labels.md) | Hosted Linux jobs name `ubuntu-26.04` / `ubuntu-26.04-arm`; no floating label; older image needs declaration. |
| `workflows/*.yml` | [hosted-runner-packages](AGENTS.d/hosted-runner-packages.md) | clang-tidy beyond 18 requires scripts/ci/install-llvm.sh first; cc.find_library requires -dev with unversioned symlink. |
| `/scripts/ci/tests/test_ci_impact.py`, `workflows/libvmaf-build-matrix.yml`, `/core/test/test_meson_secret_env_sanitization.py` | [macos-tmate](AGENTS.d/macos-tmate.md) | Triple condition on tmate step (failure, macOS, workflow_dispatch) stays intact; step placed after Run tests. |
| `/scripts/ci/tests/test_ci_impact.py`, `workflows/libvmaf-build-matrix.yml`, `/scripts/ci/run_meson_test.py`, `/core/test/test_meson_secret_env_sanitization.py` | [meson-sanitization](AGENTS.d/meson-sanitization.md) | Every workflow step running Meson/Ninja test invokes run_meson_test.py; resolve Python before sudo. |
| `workflows/lint-and-format.yml`, `/scripts/sync-pelorus-interop.sh` | [pelorus-mirror](AGENTS.d/pelorus-mirror.md) | Pre-Commit job verifies exact declared commit of vidiko/pelorus before pre-commit; no moving branch or tag. |
| `/pyproject.toml`, `/renovate.json`, `/scripts/ci/tests/test_renovate_review_hold.py`, `/scripts/ci/test_git_fixture_isolation.py`, `/scripts/dev/tests/test_relicense_fork_files.py`, `/scripts/ci/test_fail_closed_ci.py` | [python-requirement](AGENTS.d/python-requirement.md) | Root pyproject.toml keeps requires-python >=3.14 without patch component; renovate excludes root requires-python. |
| `workflows/readme-badges.yml` | [readme-badges](AGENTS.d/readme-badges.md) | Render job on master only; both checkouts at github.sha; publish job contents: write only; no workflow_run trigger. |
| `workflows/release-please.yml`, `workflows/supply-chain.yml`, `/release-please-config.json`, `/.release-please-manifest.json`, `/scripts/release/verify-release-version.sh`, `/dev/Containerfile`, `/scripts/release/tests/test_distribution.py`, `/scripts/ci/tests/test_intel_oneapi_lock.py`, `/scripts/release/tests/test-publication-environment-binding.sh` | [release-fan-out](AGENTS.d/release-fan-out.md) | Single root draft release; one-shot release-as/bootstrap-sha; release-publish env; native stage; tag-bound recovery. |
| `/renovate.json`, `/scripts/ci/tests/test_renovate_file_patterns.py`, `/docs/development/dependency-bot.md`, `/scripts/ci/tests/test_renovate_review_hold.py`, `/scripts/ci/test_git_fixture_isolation.py`, `/scripts/ci/test_fail_closed_ci.py` | [renovate-bot](AGENTS.d/renovate-bot.md) | Mend Renovate GitHub App (ADR-0387) reads in-tree renovate.json; dependabot.yml stays disabled. |
| `/scripts/ci/tests/test_ci_aggregator_tier.py`, `/scripts/ci/tests/test_hiss_replay_contract.py`, `workflows/required-aggregator.yml`, `workflows/aggregator-restart.yml`, `/scripts/ci/check-aggregator-names.sh`, `/scripts/ci/plan-ci-impact.py` | [required-aggregator](AGENTS.d/required-aggregator.md) | Aggregator runs on drafts; gates route in-job without paths filters; display names <=30 chars and match aggregator. |
| `workflows/rule-enforcement.yml`, `/scripts/ci/check-research-digest-ids.py` | [research-digest-baseline](AGENTS.d/research-digest-baseline.md) | Rules workflow passes PR exact base.sha to check-research-digest-ids; full-history checkout; no bootstrap-from-ref. |
| `workflows/rule-enforcement.yml`, `PULL_REQUEST_TEMPLATE.md`, `/scripts/ci/test_fail_closed_ci.py` | [rule-enforcement](AGENTS.d/rule-enforcement.md) | Only deep-dive-checklist blocks; opt-out regex and port exemption stay in sync; advisory paths mirror ADRs. |
| `/scripts/ci/tests/test_plan_ci_impact_action.py`, `/scripts/ci/tests/test_ci_impact.py`, `workflows/tests-and-quality-gates.yml`, `/docs/state.md`, `/core/test/test_meson_secret_env_sanitization.py`, `/scripts/ci/tests/test_python_dependency_locks.py` | [sanitizer-matrix](AGENTS.d/sanitizer-matrix.md) | Enumerate tests via meson introspect; per-sanitizer exclusions track real open bugs; never widen without ADR. |
| `workflows/scorecard.yml`, `/scripts/ci/scorecard_gate.py`, `/scripts/ci/tests/test_scorecard_*.py` | [scorecard-lane](AGENTS.d/scorecard-lane.md) | upload-sarif commit SHA resolves; publisher restricted to approved actions; artifact binds run ID and event SHA. |
| `workflows/security-scans.yml`, `/scripts/ci/test_security_workflow_contract.py`, `/.semgrep.yml`, `/requirements/locks/build.txt`, `/scripts/ci/tests/test_semgrep_cleanup_process_control.py`, `/scripts/ci/tests/test_semgrep_new_session_leader_kill.py`, `/scripts/ci/tests/test_semgrep_float_identity.py` | [security-scans](AGENTS.d/security-scans.md) | .semgrep.yml owns Semgrep OSS; CodeQL builds in runner.temp; event in concurrency; every CodeQL language, every event. |
| `workflows/*.yml`, `PULL_REQUEST_TEMPLATE.md` | [upstream-merge](AGENTS.d/upstream-merge.md) | Preserve fork-added workflows; prefer fork version on clashes; never overwrite PULL_REQUEST_TEMPLATE.md. |
| `/scripts/ci/tests/test_ci_impact.py`, `workflows/libvmaf-build-matrix.yml`, `/core/test/test_meson_secret_env_sanitization.py` | [windows-runners](AGENTS.d/windows-runners.md) | Windows CUDA installs direct packages without Jimver; Windows ARM64 native MSVC toolset and PE machine check. |
| `/scripts/ci/tests/test_ci_impact.py`, `workflows/libvmaf-build-matrix.yml`, `workflows/windows-tester-bundle.yml`, `/build-config.env`, `/scripts/ci/test_windows_sycl_toolset_contract.py`, `/scripts/ci/test_ffmpeg_series_pin.py`, `/scripts/ci/tests/test_check_old_org_refs.py`, `/scripts/ci/tests/test_prefetch_go_modules.py`, `/core/test/test_meson_secret_env_sanitization.py` | [windows-sycl-toolset](AGENTS.d/windows-sycl-toolset.md) | Shared Windows SYCL pin in build-config.env. Verify installer size and SHA-256. Probe AOT before configure. |
