- Let the [merge train](scripts/dev/merge_train_guard.py) inspect queues of 100 or more open PRs.
  It reports all ineligible PRs with auto-merge enabled before it stops and avoids a second lookup for each fork.
