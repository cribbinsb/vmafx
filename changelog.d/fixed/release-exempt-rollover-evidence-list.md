- **Release PR exemption covers the whole changelog cut:** the fragment rollover also
  empties the evidence-link exception list, and that path was missing from the release
  PR's allow-list, so the authoring gates refused the cut. The list now holds it, and
  [a test](scripts/release/tests/test-rollover-changelog-fragments.sh) feeds every path a
  real rollover writes into [the exemption](scripts/ci/release-pr-exempt.sh).
