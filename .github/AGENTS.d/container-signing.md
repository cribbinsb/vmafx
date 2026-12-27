---
paths:
  - .github/workflows/docker-publish-production.yml
  - .github/workflows/docker-publish-operator-node.yml
  - .github/workflows/release-image.yml
  - .github/workflows/supply-chain.yml
  - scripts/release/tests/test_distribution.py
  - scripts/ci/tests/test_pr_time_verify_workflows.py
  - scripts/release/tests/test-docker-publish-source-binding.sh
  - scripts/release/tests/test-publication-environment-binding.sh
invariant: Every container image dual-signed with cosign and attest-build-provenance; SBOM attached; smoke verifies cosign.
---
# Signing + attestation chain invariants (ADR-0902)

Container builds in `.github/workflows/docker-publish-production.yml`,
`.github/workflows/docker-publish-operator-node.yml` and
`.github/workflows/release-image.yml`, plus release-blob signing
in `.github/workflows/supply-chain.yml`, carry multi-layer signing chain
load-bearing for
[release.md](../../docs/development/release.md) consumer verification recipes.

- Every container build job (CPU, CUDA, ROCm, oneAPI, Python MCP server, Go
  scoring server, operator, node)
  must run
  **both** `cosign sign --yes` **and** `actions/attest-build-provenance@<v4>`
  against same `${{ steps.push.outputs.digest }}`. Two
  attestations cover different consumer toolchains (cosign for
  Sigstore-native consumers, `gh attestation verify` for GitHub-native
  consumers); neither replaces other. Removing either side is
  policy change, needs superseding ADR.
- `release-image.yml` = reusable workflow (`workflow_call` only) for operator,
  server, controller, CPU node. Its `build` job builds, signs, attests own
  `steps.push.outputs.digest`: SLSA Build Level 3, HISS-11 measures it. Never
  add other trigger, never import artifact or restore attested files before
  attest step, never move attest back to caller. Callers pass
  `validate-release` outputs unchanged, `needs: validate-release`.
  Certificate identity = `release-image.yml@<ref>`. Original builds up to
  v0.1.2 carry `docker-publish-operator-node.yml@<ref>`; recovery run after
  v0.1.2 signs older tag as `release-image.yml` too: keep all three in
  consumer docs (`docs/development/release.md`).
- Both Docker workflows start with tag-bound validation job. Release or
  manual recovery must identify same published, non-prerelease ordinary
  SemVer tag through input, `GITHUB_REF`, `GITHUB_SHA`, checkout, and
  coordinated version files. Every image build needs that validation job,
  checks out its tag output; never restore branch-ref checkout with
  independently supplied publish tag.
- Every job running `actions/attest-build-provenance@*` needs
  `attestations: write` in its `permissions:` block. Adding new GPU
  variant without this permission silently disables GitHub-native
  attestation for that variant.
- Every container build job must generate CycloneDX SBOM with syft, attach
  it to same digest with `cosign attest`, upload JSON artifact.
  These steps are release gates: never add `continue-on-error` or other
  best-effort handling. Workflow summary must require every build job to
  finish with `success`; skipped GPU or server build is not accepted
  release result.
- Each Docker workflow's smoke job must run `cosign verify` against every
  freshly-pushed image it consumes before pulling and running it. Skipping
  this verification
  would re-open gap that ADR-0902 §G3 closed (compromised CI token
  pushes unsigned image; smoke test passes).
- Production GPU smoke consumes digest output from all three vendor
  build jobs, verifies each signature, then runs driver-independent
  `--version` entrypoint. Keep it in summary gate; GPU hardware is not
  required to catch broken runtime dependency closure.
- Certificate-identity regex in
  [`release.md`](../../docs/development/release.md) §"Consumer verification
  recipes" assumes workflow file path
  `.github/workflows/docker-publish-production.yml`,
  `.github/workflows/docker-publish-operator-node.yml`,
  `.github/workflows/release-image.yml` and
  `.github/workflows/supply-chain.yml`. Renaming or splitting these
  workflows requires updating both docs AND any cached consumer
  scripts (deprecated regex stays valid for old image digests in Rekor).
- `release-image.yml` = public reusable workflow: any repository can call it,
  run signs as this file. Both jobs keep
  `if: github.repository == 'vidiko/vmafx'`; every verifier of its images
  passes `--certificate-github-workflow-repository vidiko/vmafx` + one exact
  ref. `test-publication-environment-binding.sh` fails without either.
- `release-image.yml` = no `cache-from`/`cache-to`, no `actions/cache`,
  buildx `cache-binary: false`. Shared cache lets other build feed layers into
  signed image, breaks SLSA Build Level 3. Same rule:
  `docker-publish-operator-node.yml` and every local action either one uses.
  Same test refuses it, + any action not in its `CACHE_FREE_ACTIONS`: read new
  action for a cache first, then list it.
- `cosign-installer` SHA-pin: every install step uses same pinned v4 SHA.
  When Renovate or manual bump updates it, every build/smoke job in both
  Docker workflows and both `supply-chain.yml` jobs must move together.
  Mixed-version chain produces signature-format mismatches, surfacing
  only at consumer-verify time.
- Server-side `release-publish` / `pypi-publish` environment preflight,
  deployment-branch policy, and reviewer binding rules for `supply-chain.yml`
  and `docker-publish-*.yml` live in
  [publication-environment-binding](../../scripts/release/AGENTS.d/publication-environment-binding.md).
