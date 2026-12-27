#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Start the Required Checks Aggregator again once a head is complete (ADR-3669).

On a pull request the aggregator takes one pass and ends: red while a sibling
workflow of the head still runs, green or red when all have ended. Nothing in
that run waits, so something has to start it again. ``aggregator-restart.yml``
calls this script when a pull-request workflow completes. In case an event was
lost, an hourly sweep reads the open pull requests in turn, about 40 an hour.

The script starts a run and never reports a verdict: the aggregator judges the
head by itself each time. It acts on the aggregator run of a head that was
created last, the one with the highest number. The ruleset goes by that run: a
re-run of an older one does not replace its result (ADR-3669). A run is started
only when

- the newest run of no sibling workflow of the head is still active,
- the head is the current head of an open pull request that is no draft,
- the run ended without success, not because it waits for an approval, and not
  because a draft started it, and
- a sibling ended after the run began. The hourly sweep also takes a run that judged nothing: a sibling was active, an owed
  check never came, or the run broke off. A red verdict on a finished head with
  every owed check present is therefore left alone. A check that never comes is
  looked for again at each sweep, up to MAX_ATTEMPTS, so no head starts itself
  in a loop.
"""

from __future__ import annotations

import math
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import ci_escalate, ci_tier

AGGREGATOR_FILE = "required-aggregator.yml"
AGGREGATOR_PATH = f".github/workflows/{AGGREGATOR_FILE}"
DRAFT_STEP = "Block draft PRs from satisfying the required check"
VERDICT_STEP = "Wait for sibling workflows + verify required-check outcomes"
JUDGED_STEP = "Judged, starts again only after another workflow"
ACTIVE = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})
RESTARTABLE = ("failure", "cancelled", "timed_out", "startup_failure")
# GitHub refuses the 51st attempt of a run and any re-run after 30 days.
MAX_ATTEMPTS = 45
MAX_AGE = timedelta(days=29)
# Four calls for most heads; the repository token allows 1000 an hour.
SWEEP_SHARE = 40
# A broken HTTP answer is a TierError, which is no ValueError.
API_ERRORS = (*ci_escalate.API_ERRORS, ci_tier.TierError)

Run = Mapping[str, object]


def _time(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _runs(data: object) -> list[dict[str, object]]:
    return list(data.get("workflow_runs", [])) if isinstance(data, dict) else []


def read_pages(
    call: ci_escalate.Api, path: str, read: Callable[[object], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Every entry of a list; one longer than MAX_PAGES is refused, not cut short."""
    found: list[dict[str, Any]] = []
    for page in range(1, ci_tier.MAX_PAGES + 2):
        entries = read(call("GET", f"{path}&per_page={ci_tier.PAGE_SIZE}&page={page}"))
        if entries and page > ci_tier.MAX_PAGES:
            raise ValueError(f"{path.split('?', 1)[0]} has more than {len(found)} entries")
        found.extend(entries)
        if len(entries) < ci_tier.PAGE_SIZE:
            break
    return found


def head_runs(call: ci_escalate.Api, repository: str, head_sha: str) -> list[dict[str, Any]]:
    """Every pull-request run of one commit."""
    path = f"/repos/{repository}/actions/runs?head_sha={head_sha}&event=pull_request"
    return read_pages(call, path, _runs)


def _began(run: Run) -> datetime:
    """The start of the run's latest attempt."""
    return _time(run.get("run_started_at") or run["created_at"])


def _number(run: Run) -> int:
    return int(str(run["id"]))


def _start_order(run: Run) -> tuple[datetime, int]:
    return _began(run), _number(run)


def split_runs(runs: Sequence[Run]) -> tuple[Run | None, list[Run]]:
    """The aggregator run of a head that was created last, and the runs of other workflows."""
    own = [run for run in runs if run.get("path") == AGGREGATOR_PATH]
    siblings = [run for run in runs if run.get("path") != AGGREGATOR_PATH]
    return max(own, key=_number, default=None), siblings


def still_running(siblings: Sequence[Run]) -> str | None:
    """Which workflows of the head still run; None = all have ended.

    Only the newest run of a workflow counts: an edit of the pull request starts
    a new Rules run, and nothing owes the result of the one before it. An older
    run that somebody started again owns the check from then on, so the run that
    started last counts beside the one with the highest number.
    """
    counted: dict[object, Run] = {}
    for order in (_number, _start_order):
        newest = {run["path"]: run for run in sorted(siblings, key=order)}
        counted.update({run["id"]: run for run in newest.values()})
    active = {ci_escalate.run_label(r) for r in counted.values() if r.get("status") in ACTIVE}
    if active:
        return f"{len(active)} workflow(s) still run: {', '.join(sorted(active))}"
    return None


def run_blocker(run: Run, now: datetime) -> str | None:
    """Why this aggregator run cannot be started again; None = it can."""
    if run.get("status") != "completed":
        return "the aggregator run has not ended"
    if run.get("conclusion") not in RESTARTABLE:
        return f"the aggregator run ended as {run.get('conclusion')}"
    if int(str(run.get("run_attempt", 1))) >= MAX_ATTEMPTS:
        return f"the aggregator run had {MAX_ATTEMPTS} attempts; push or edit the pull request"
    if now - _time(run["created_at"]) > MAX_AGE:
        return "the aggregator run is too old to re-run; push or edit the pull request"
    return None


def open_pulls(call: ci_escalate.Api, repository: str) -> list[dict[str, Any]]:
    """Every open pull request."""

    def read(data: object) -> list[dict[str, Any]]:
        if not isinstance(data, list):
            raise ValueError("the pull-request list is not a list")
        return data

    return read_pages(call, f"/repos/{repository}/pulls?state=open", read)


def is_current_head(call: ci_escalate.Api, repository: str, run: Run) -> bool:
    """Whether the run's commit is the head of an open pull request that is no draft.

    The branch of the run is asked first, one call. Another pull request can have
    the same commit after the run's own one was closed, so a miss there reads
    every open pull request. GitHub's list of the pull requests of a commit does
    not name those from forks.
    """

    def ready(pulls: object) -> bool:
        return isinstance(pulls, list) and any(
            pull["head"]["sha"] == run["head_sha"] and not pull.get("draft") for pull in pulls
        )

    source = run.get("head_repository")
    owner = source.get("owner", {}).get("login") if isinstance(source, dict) else None
    if owner:
        head = quote(f"{owner}:{run['head_branch']}", safe="")
        if ready(call("GET", f"/repos/{repository}/pulls?state=open&head={head}&per_page=100")):
            return True
    return ready(open_pulls(call, repository))


def step_conclusions(call: ci_escalate.Api, repository: str, run: Run) -> dict[str, object]:
    """The step conclusions of the run's latest attempt."""
    data = call("GET", f"/repos/{repository}/actions/runs/{run['id']}/jobs?per_page=100")
    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    return {step["name"]: step.get("conclusion") for job in jobs for step in job.get("steps", [])}


def has_judged(steps: Mapping[str, object]) -> bool:
    """Whether the run's latest attempt gave a verdict.

    A run of the workflow before ADR-3669 has no such step; its red result counts.
    """
    if JUDGED_STEP in steps:
        return steps[JUDGED_STEP] == "success"
    return steps.get(VERDICT_STEP) == "failure"


def verdict_blocker(steps: Mapping[str, object], *, due: bool) -> str | None:
    """Why the steps of a red run speak against a new pass; None = they do not."""
    if steps.get(DRAFT_STEP) == "failure":
        return (
            "a draft started the newest aggregator run; edit the ready pull request for a new one"
        )
    if not due and has_judged(steps):
        return "the aggregator has judged this head"
    return None


def restart_head(
    call: ci_escalate.Api, repository: str, head_sha: str, *, sweep: bool, now: datetime
) -> str:
    """Start the aggregator of one head again when it is due; returns what was done."""
    own, siblings = split_runs(head_runs(call, repository, head_sha))
    if own is None:
        return "left alone, the head has no aggregator run"
    reason = still_running(siblings) or run_blocker(own, now)
    if reason is not None:
        return f"left alone, {reason}"
    due = any(_time(item["updated_at"]) >= _began(own) for item in siblings)
    if not due and not sweep:
        return "left alone, every workflow ended before the aggregator run began"
    if not is_current_head(call, repository, own):
        return "left alone, not the head of an open pull request that is ready for review"
    reason = verdict_blocker(step_conclusions(call, repository, own), due=due)
    if reason is not None:
        return f"left alone, {reason}"
    call("POST", f"/repos/{repository}/actions/runs/{own['id']}/rerun")
    return f"started aggregator run {own['id']} again"


def sweep_heads(call: ci_escalate.Api, repository: str, now: datetime) -> list[str]:
    """The share of the open pull-request heads that this hour reads.

    The share follows from the pull request's number alone, so no head can be
    crowded out by others. The number of shares is a power of two: the hour that
    reads a pull request with N shares also reads it with N/2, N/4 and so on, so
    a changing count of pull requests cannot make a head miss its turn.
    """
    ready = [pull for pull in open_pulls(call, repository) if not pull.get("draft")]
    needed = max(1, math.ceil(len(ready) / SWEEP_SHARE))
    shares = 1 << (needed - 1).bit_length()
    turn = int(now.timestamp() // 3600) % shares
    due = [pull for pull in ready if int(str(pull["number"])) % shares == turn]
    print(f"aggregator-restart: {len(due)} of {len(ready)} heads, share {turn + 1} of {shares}")
    return list(dict.fromkeys(str(pull["head"]["sha"]) for pull in due))


def restart_heads(
    call: ci_escalate.Api, repository: str, heads: Sequence[str], *, sweep: bool, now: datetime
) -> int:
    """Work through the heads; one that fails is named and does not stop the rest."""
    failed = 0
    for head_sha in heads:
        try:
            done = restart_head(call, repository, head_sha, sweep=sweep, now=now)
        except API_ERRORS as exc:
            failed += 1
            done = ci_escalate.failure({"name": "aggregator"}, exc)
        print(f"aggregator-restart: {head_sha}: {done}", flush=True)
    return failed


def main() -> int:
    env = os.environ
    token = env.get("GH_TOKEN", "")
    repository = env.get("GITHUB_REPOSITORY", "")
    if not token or not repository:
        print("aggregator-restart: GH_TOKEN and GITHUB_REPOSITORY are required", file=sys.stderr)
        return 2
    call = ci_escalate.api_call(env.get("GITHUB_API_URL", "https://api.github.com"), token)
    head_sha = env.get("HEAD_SHA", "")
    now = datetime.now(timezone.utc)
    try:
        heads = [head_sha] if head_sha else sweep_heads(call, repository, now)
    except API_ERRORS as exc:
        print(f"aggregator-restart: {exc}", file=sys.stderr)
        return 1
    failed = restart_heads(call, repository, heads, sweep=not head_sha, now=now)
    if failed:
        print(f"aggregator-restart: {failed} of {len(heads)} heads failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
