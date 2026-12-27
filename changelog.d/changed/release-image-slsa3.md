- The `vmafx-operator`, `vmafx-server`, `vmafx-controller` and CPU `vmafx-node`
  images are now built, signed and attested in one reusable workflow,
  [`release-image.yml`](.github/workflows/release-image.yml), which meets the
  declared SLSA Build Level 3. If you verify these images, use
  `release-image.yml` as the signing workflow for releases after `v0.1.2`;
  earlier releases keep `docker-publish-operator-node.yml`. Also pass
  `--certificate-github-workflow-repository vidiko/vmafx`, which refuses a
  signature made by another repository that calls the workflow
  ([recipe](docs/development/release.md#consumer-verification-recipes)).
