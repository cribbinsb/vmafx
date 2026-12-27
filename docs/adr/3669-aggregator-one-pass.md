# ADR-3669: The required aggregator takes one pass on a pull request

- **Status**: Accepted
- **Date**: 2026-12-24
- **Deciders**: Maintainers
- **Tags**: `ci`

## Context

The Required Checks Aggregator ([ADR-0313](0313-ci-required-checks-aggregator.md))
started with the other workflows of a push and polled until the last required
check had reported. It held a hosted runner for that whole time, also while the
checks it waited for were still queued for a runner.

On 2026-12-24 the aggregators of the open pull requests held 25 runner slots
while 568 jobs were queued. The jobs that would have ended the wait could not
start, because the waiting jobs had the slots. Contributor pull requests stood
still.

## Decision

On `pull_request` the aggregator takes one pass and ends:

- A sibling workflow of the head is still active and a check is missing or
  running: the run ends red with "Not decided yet" and names the workflows. It
  sleeps for nothing.
- Every sibling has ended: it judges, with the same names and rules as before.
- Every sibling has ended but GitHub has not registered a dependent check yet:
  it polls at most 15 times, at most 60 seconds apart. If the checks still do
  not settle, it fails. An owed check has two minutes to appear in every
  attempt; a hardware lane whose switch is off is not waited for. A check that
  is still absent then fails the run, and the hourly sweep looks again.

Only the newest run of a sibling workflow counts as active. An edit of the pull
request starts a new `Rules` run on the same head, and the result of the one
before it is not owed. An older run counts again while a required check still
runs, because that check may be its own.

`.github/workflows/aggregator-restart.yml` starts the newest aggregator run of the
head, the one with the highest number, again when a pull-request workflow completes
(`scripts/ci/aggregator_restart.py`). An hourly sweep does the same for heads
whose event was lost, and for runs that ended without a verdict. The aggregator
marks a verdict, not its absence, so a run that broke off is looked at again. The
sweep reads the open pull requests in shares of at most about
40, so with 110 of them every head is read once in four hours; reading all of
them each hour would take a third of the token's 1000 calls. The number of
shares is a power of two, so that a changing number of pull requests cannot make
a head miss its turn. It starts runs and never reports a verdict.

On `merge_group`, on a master push and on a manual start the aggregator waits as
before: those runs have no restart, and a queue entry must get its verdict from
the run GitHub started for it.

The required context, its producer, the `required` list and the tier rules stay
as they are.

`workflow_run` is the trigger because it runs the default branch's copy with a
token that may re-run workflows, also for a pull request from a fork. The job
checks out the default branch only, and the commit id is the only value it takes
from the event. `actions: write` is granted to that one job.

The zizmor audit `dangerous-triggers` reports every use of `workflow_run`, and
the README badges avoid the trigger for that reason
([ADR-3519](3519-readme-badges-rendered-branch.md)). The two dangers it names do
not arise here: no code or artifact of the pull request is read, and a branch
name decides nothing. The badges can wait for a timer; a pull request that waits
an hour for its merge gate can not.

## Alternatives considered

| Option | For | Against |
| --- | --- | --- |
| One pass, restarted by `workflow_run` (chosen) | No runner is held; the verdict stays in the aggregator | The check is red, not yellow, until the head is complete |
| Post a separate pending check run through the API | Yellow while waiting | Needs `checks: write`, and a second place that can turn the required context green |
| Longer polling intervals | Smallest change | The runner is held all the same |
| A `needs` job in one large workflow | GitHub does the waiting | Merges 27 workflows with their own triggers and path routing into one |
| Self-hosted runner for the aggregator | No hosted slot used | The merge gate would depend on one machine |

## Consequences

- **Positive**: a pull request holds no runner while its checks are queued.
- **Negative**: the required check of an unfinished pull request reads red. Its
  message says that nothing was judged and which workflows still run.
- **Negative**: GitHub refuses a 51st attempt of a run and a re-run after 30
  days. The restart stops at 45 attempts and 29 days and says so; a push or an
  edit of the pull request starts a new run.
- **Neutral**: the restart takes the aggregator run that was created last, not the
  one that started last. Measured on #3808 on 2026-12-10: the older run was
  repeated and ended green at 09:49, the newer one had ended red at 09:38, and
  the pull request stayed blocked with both in its status rollup. #3747, #3926,
  #3948, #3952 and #3858 merged with an older red run and a newer green one.
  GitHub does not document the rule; both observations fit this one.
- **Negative**: two pull requests with the same head commit share one check. If
  a draft created the newest run, its red result stands and no restart can change
  it. The restart says so; an edit of the ready pull request creates a newer run.
  A run of one of the two can also delay the restart for the other until it ends.
  The runs API names no pull request for a run from a fork, so the runs cannot be
  told apart. If the pull request of the newest run is closed, any open one with
  the commit is enough for a restart.
- **Negative**: the restart counts two runs of a sibling workflow, the one with
  the highest number and the one that started last. The aggregator counts any
  older active run while a required check runs. With three or more runs of one
  workflow on a commit the restart can therefore start a pass that ends undecided
  again; the 45 attempts bound that.
- **Neutral**: a run that waits for the approval of a fork's workflows is left
  alone. The completion of the approved workflows starts the aggregator again.
- **Neutral**: `workflow_run` and `schedule` read the default branch, so the
  restart works from the merge of this change on, and not on its own pull request.

## References

- `req` (2026-12-24, ledger `vmafx-aggregator-no-runner-wait-20261224`): the
  aggregator shall hold no runner while it waits on a pull request, and shall
  start again when the last sibling workflow of the head completes; names and
  tier rules stay, merge groups may keep waiting (paraphrased).
- [ADR-3293](3293-aggregator-owed-contexts-must-succeed.md): owed contexts must
  succeed.
- [ADR-3551](3551-aggregator-edited-window.md): the window for edited pull requests.
- [ADR-3557](3557-aggregator-same-head-queue.md): one queue per head.
- [GitHub: re-running workflows and jobs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)
- [GitHub: `workflow_run`](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)
