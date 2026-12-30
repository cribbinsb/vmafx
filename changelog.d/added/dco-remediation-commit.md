- **DCO check:** the author of an unsigned commit can add the sign-off with a
  [remediation commit](docs/development/dco.md#add-a-missing-sign-off-without-rewriting-the-branch)
  instead of rewriting a published branch. The pre-push check now runs before
  the test suites, so a missing sign-off is reported at once.
