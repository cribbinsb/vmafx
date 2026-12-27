- **Pull requests no longer have to be up to date with `master` before they
  enter the merge queue.** The queue still tests each one on top of the current
  `master`, so one merge no longer restarts the CI of all other ready pull
  requests. A release cut is checked again in the queue: every tester leg and a
  full release dry run must be green on the exact commit it is cut on
  ([ADR-3672](docs/adr/3672-no-up-to-date-rule-before-queue.md)).
