- **CI: merge-queue runs build and test only what the group changes.**
  `scripts/ci/plan-ci-impact.py` now routes `merge_group` events by the
  group's own `base..head` diff with the same ancestor check as a push,
  falling back to the full impact plan when the base is absent, zero, or not
  an ancestor of the head. Every workflow step that invokes the planner now
  passes `github.event.merge_group.base_sha` as its base, while the CI tier
  stays `full`. See [ADR-3657](docs/adr/3657-merge-group-impact-route.md).
