# Design notes: release-image.yml

`.github/workflows/release-image.yml` builds, signs and attests one
multi-platform release image. `docker-publish-operator-node.yml` calls it once
each for vmafx-operator, vmafx-server, vmafx-controller and the CPU vmafx-node.
It cannot be started any other way: its only trigger is `workflow_call`.

## Why a reusable workflow

SLSA Build Level 3 asks that the provenance is signed by something the build
itself cannot steer. GitHub's keyless certificate names the workflow file that
ran the signing job. Here that file is the reusable workflow, so the
certificate says which steps built, signed and attested the image. The signing
identity of these images is therefore `release-image.yml`, not the caller
([what consumers check](../release.md#consumer-verification-recipes)).

The identity does not vouch for what was built. The Dockerfile and its stage
are inputs, and the checkout takes the calling repository. A public repository's
reusable workflow can be called from any other repository, and that run would
sign as `release-image.yml` too. Two checks close this:

- Both jobs run only when `github.repository` is `vidiko/vmafx`. In a called
  workflow that value names the caller. A fork that publishes its own images
  changes the name in its copy, as it does for the verify steps.
- The verify steps and the consumer recipes pass
  `--certificate-github-workflow-repository vidiko/vmafx` and one exact ref.
  This also refuses a run of a changed copy of the file, for example from the
  head of a pull request.

Each `build` job signs and attests the digest that its own build step pushed.
It downloads no artifact before that, and it neither reads nor writes a shared
cache. Build Level 3 asks that one build cannot place entries in a cache that
another build uses
([SLSA v1.0, Isolated](https://slsa.dev/spec/v1.0/requirements)). A release run
can read the cache of the default branch, so a layer from there would be signed
without having been built here. A rerun therefore builds from the start. The
source image reuses the layers in the builder of the same job. The images of
`docker-publish-production.yml` still build with a shared cache; this statement
does not cover them.

`test-publication-environment-binding.sh` checks this for both workflow files and
for each local action they use, such as `image-licence-artifacts`. It accepts
only the actions in its `CACHE_FREE_ACTIONS` list, and it refuses an image build
in a shell step. Before you add an action to that list, read whether it restores
a cache.

## Inputs

| Input | Meaning |
| --- | --- |
| `name` | short image name; prefix of the job's artifacts |
| `image` | repository on ghcr.io, owner included |
| `file`, `target` | Dockerfile and stage of the image |
| `source-target` | stage that exports the corresponding source |
| `extra-build-args` | build arguments beyond the version ones, one per line |
| `tag`, `is-latest`, `recovery`, `recipe-sha`, `source-sha` | outputs of the caller's `validate-release` job, passed unchanged |

## build

- One job per architecture, each on its own native runner
  ([ADR-1349](../../adr/1349-native-arch-node-image-build.md)). Under QEMU the
  arm64 Go build took 30 to 35 minutes, the libvmaf and CGO build 46 of its 60,
  and the FFmpeg build of the node image ran past its 120-minute limit on every
  v1.0.0-rc.1 attempt.
- A recovery dispatch builds the tag's source with the build recipe of the
  default-branch commit it runs from
  ([ADR-1347](../../adr/1347-image-recovery-from-default-branch.md)), including
  the patches to the bundled FFmpeg (ADR-1350). Nothing else moves.
- The corresponding source of the platform image is built from the same stages
  and pushed by digest (ADR-1503 rule 5, ADR-1513).

## publish

- Merges the two platform digests into the published index and signs and
  attests the index as well.
- Attests one SPDX SBOM per platform on its digest and merges the platform
  source images into `<tag>-source` (ADR-1503, ADR-1513).

## Environment and permissions

Both jobs run in the `release-publish` environment. A job that calls a reusable
workflow cannot name an environment, so the callers carry only the permissions,
and
[`test-publication-environment-binding.sh`](../../../scripts/release/tests/test-publication-environment-binding.sh)
checks that write permissions are handed to this workflow only.
