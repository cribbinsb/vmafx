## Release images in one reusable workflow (2026-12-23)

`fix/release-image-slsa3`. A rebase or upstream sync keeps:

- the build, signature and attestation of the operator, server, controller and CPU node images in
  `.github/workflows/release-image.yml`. A change to those steps in an older branch of
  `docker-publish-operator-node.yml` moves there; the caller jobs only pass inputs.
- `on: workflow_call` as the only trigger of that file, and the attestation in the same job as the
  build, with no artifact download before it. `praetorctl audit` (HISS-11) measures both.
- no `cache-from` in `.github/actions/image-licence-artifacts/action.yml`: signing jobs build the
  source image there.
- the signing identity in the verification recipes: `release-image.yml` after `v0.1.2`,
  `docker-publish-operator-node.yml` for older tags and for the `-sycl` node image.
