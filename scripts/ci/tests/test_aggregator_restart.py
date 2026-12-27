#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The aggregator holds no runner on a pull request and starts again by itself (ADR-3669)."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.ci import aggregator_restart, ci_escalate, ci_tier
from scripts.ci.pr_workflow_budget import pr_workflows
from scripts.ci.required_aggregator_harness import SimulationControls, run_required_aggregator

ROOT = Path(__file__).resolve().parents[3]
REPO = "vidiko/vmafx"
SHA = "a" * 40
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
CHECK = "Ubuntu gcc"
WORKFLOWS = ROOT / ".github/workflows"


def at(minutes: int) -> str:
    return (NOW + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def run(run_id: int, path: str, **extra: object) -> dict[str, object]:
    return {
        "id": run_id,
        "name": path,
        "path": f".github/workflows/{path}",
        "status": "completed",
        "conclusion": "success",
        "head_sha": SHA,
        "head_branch": "fix/example",
        "head_repository": {"owner": {"login": "contributor"}},
        "run_attempt": 1,
        "created_at": at(-60),
        "run_started_at": at(-60),
        "updated_at": at(-10),
        **extra,
    }


def aggregator(run_id: int = 50, **extra: object) -> dict[str, object]:
    return run(run_id, "required-aggregator.yml", **{"conclusion": "failure", **extra})


class FakeApi:
    """A recording stand-in for the Actions and pull-request API."""

    def __init__(self, runs: list[dict[str, object]], **answers: object) -> None:
        self.runs = runs
        self.pulls = answers.get("pulls", [{"head": {"sha": SHA}, "draft": False}])
        self.own_pulls = answers.get("own_pulls", self.pulls)
        self.steps = answers.get("steps", ended())
        self.run_steps = answers.get("run_steps", {})
        self.refuse_post = bool(answers.get("refuse_post"))
        self.broken = str(answers.get("broken", "no path"))
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, path: str) -> object:
        self.calls.append((method, path))
        if self.broken in path:
            raise ci_tier.TierError("broken HTTP answer")
        if method == "POST":
            if self.refuse_post:
                raise urllib.error.HTTPError(path, 403, "refused", Message(), None)
            return {}
        if "&head=" in path:
            return self.own_pulls
        if "/jobs?" in path:
            assert isinstance(self.steps, dict) and isinstance(self.run_steps, dict)
            steps = self.run_steps.get(int(path.split("/")[-2]), self.steps)
            return {"jobs": [{"steps": [{"name": n, "conclusion": c} for n, c in steps.items()]}]}
        if "/pulls?" in path:
            return self.page(self.pulls, path) if isinstance(self.pulls, list) else self.pulls
        return {"workflow_runs": self.page(self.runs, path)}

    @staticmethod
    def page(entries: list[Any], path: str) -> list[Any]:
        """The part of a list that the ``page`` of the query names."""
        query = parse_qs(urlsplit(path).query)
        size, number = int(query["per_page"][0]), int(query["page"][0])
        return entries[(number - 1) * size : number * size]

    def started(self) -> list[str]:
        return [path for method, path in self.calls if method == "POST"]


def ended(judged: str = "skipped", **steps: str) -> dict[str, str]:
    """The step conclusions of a red run; it judged nothing unless told so."""
    return {
        aggregator_restart.VERDICT_STEP: "failure",
        aggregator_restart.JUDGED_STEP: judged,
        **steps,
    }


JUDGED = ended("success")
DRAFT = {aggregator_restart.DRAFT_STEP: "failure"}


def restart(api: FakeApi, *, sweep: bool = False) -> str:
    return aggregator_restart.restart_head(api, REPO, SHA, sweep=sweep, now=NOW)


class OnePassOnPullRequests(unittest.TestCase):
    """The planted case of the order: a pending sibling must not hold the runner."""

    def pending(self, trigger: str, **extra: object) -> tuple[list[str], list[int]]:
        sleeps: list[int] = []
        build = {"path": ".github/workflows/build.yml", "name": "Build", "event": "pull_request"}
        failures = run_required_aggregator(
            CHECK,
            None,
            event=trigger,
            workflow_runs=[{**build, "status": "in_progress", **extra}],
            sleeps=sleeps,
        )
        return failures, sleeps

    def test_active_sibling_ends_the_run_without_waiting(self) -> None:
        for status in sorted(aggregator_restart.ACTIVE):
            with self.subTest(status=status):
                failures, sleeps = self.pending("pull_request", status=status)
                self.assertEqual(sleeps, [])
                self.assertEqual(len(failures), 1)
                self.assertIn("Not decided yet, 1 workflow(s)", failures[0])
                self.assertIn("Build", failures[0])

    def test_failed_check_is_named_while_a_sibling_runs(self) -> None:
        failures = run_required_aggregator(
            CHECK,
            "failure",
            absent_checks=("go vet + go test",),
            workflow_runs=[
                {"path": ".github/workflows/go-ci.yml", "event": "pull_request", "status": "queued"}
            ],
        )
        self.assertIn(f"Failed so far: {CHECK}", failures[0])

    def test_complete_head_is_green_without_waiting(self) -> None:
        sleeps: list[int] = []
        failures = run_required_aggregator(CHECK, "success", sleeps=sleeps)
        self.assertEqual((failures, sleeps), ([], []))

    def test_another_event_or_the_own_run_does_not_count_as_a_sibling(self) -> None:
        own = {"path": aggregator_restart.AGGREGATOR_PATH}
        for extra in ({"event": "push"}, own):
            with self.subTest(extra=extra):
                failures, _ = self.pending("pull_request", **extra)
                self.assertFalse([text for text in failures if "1 workflow(s)" in text])

    def test_settling_is_bounded(self) -> None:
        sleeps: list[int] = []
        failures = run_required_aggregator(
            CHECK, None, sleeps=sleeps, controls=SimulationControls(clock_step_ms=0)
        )
        self.assertTrue(failures)
        self.assertLessEqual(len(sleeps), 15)
        self.assertLessEqual(max(sleeps), 60_000)

    def test_a_wait_that_never_settles_fails_although_every_check_is_green(self) -> None:
        tier = {"name": "Decide the CI tier", "status": "in_progress", "conclusion": None}
        failures = run_required_aggregator(CHECK, "success", extra_checks=[tier])
        self.assertEqual(len(failures), 1, failures)
        self.assertIn("did not settle", failures[0])

    def attempt(self, status: str | None, absent: tuple[str, ...], **env: str) -> list[int]:
        """The sleeps of one run that starts ten minutes after its creation."""
        sleeps: list[int] = []
        event = env.pop("event", "pull_request")
        failures = run_required_aggregator(
            CHECK,
            status,
            event=event,
            env=env,
            absent_checks=absent,
            controls=SimulationControls(
                advance_sleep=True, clock_step_ms=0, start_delay_ms=600_000
            ),
            sleeps=sleeps,
        )
        self.assertEqual(bool(failures), status is None or "true" in env.values(), failures)
        return sleeps

    def test_every_attempt_waits_for_an_owed_check_to_register(self) -> None:
        for event in ("pull_request", "merge_group", "push"):
            for number in ("1", "2"):
                with self.subTest(event=event, attempt=number):
                    sleeps = self.attempt(None, (), event=event, GITHUB_RUN_ATTEMPT=number)
                    self.assertGreaterEqual(sum(sleeps), 120_000)
                    self.assertLessEqual(sum(sleeps), 240_000)

    def test_a_check_that_never_came_leaves_the_mark_for_the_sweep(self) -> None:
        marks: dict[str, str] = {}
        grace_over = SimulationControls(advance_sleep=True, clock_step_ms=0)
        failures = run_required_aggregator(CHECK, None, controls=grace_over, outputs=marks)
        self.assertIn(CHECK, failures[0])
        self.assertNotIn("judged", marks)
        self.assertTrue(run_required_aggregator(CHECK, "failure", outputs=marks))
        self.assertEqual(marks.get("judged"), "true")

    def test_every_final_failure_of_the_script_leaves_the_mark(self) -> None:
        """The mark stands before both edited-event failures and before the verdict."""
        text = (WORKFLOWS / "required-aggregator.yml").read_text(encoding="utf-8")
        mark = r"core\.setOutput\('judged', 'true'\);\s+core\.setFailed\(\s*"
        self.assertRegex(text, mark + "'Ambiguous edited-event workflow runs")
        self.assertRegex(text, mark + r"failureParts\.join\(")
        self.assertEqual(text.count("core.setOutput('judged', 'true')"), 3)

    def test_an_active_sibling_or_an_unsettled_head_is_no_verdict(self) -> None:
        tier = {"name": "Decide the CI tier", "status": "in_progress", "conclusion": None}
        build = {"path": ".github/workflows/build.yml", "event": "pull_request"}
        cases: list[dict[str, Any]] = [
            {"workflow_runs": [{**build, "status": "queued"}], "extra_checks": [tier]},
            {"extra_checks": [tier]},
        ]
        for case in cases:
            with self.subTest(case=case):
                marks: dict[str, str] = {}
                self.assertTrue(run_required_aggregator(CHECK, "success", outputs=marks, **case))
                self.assertNotIn("judged", marks)

    def test_an_older_run_of_the_same_workflow_does_not_count(self) -> None:
        rules = {"path": ".github/workflows/rule-enforcement.yml", "event": "pull_request"}
        old = {**rules, "id": 1, "status": "queued"}
        new = {**rules, "id": 2, "status": "completed"}
        failures = run_required_aggregator(CHECK, None, workflow_runs=[new, old])
        self.assertNotIn("Not decided yet", failures[0])
        new, old = {**new, "status": "queued"}, {**old, "status": "completed"}
        failures = run_required_aggregator(CHECK, None, workflow_runs=[new, old])
        self.assertIn("Not decided yet, 1 workflow(s)", failures[0])

    def test_an_older_run_that_still_owns_a_check_ends_the_pass(self) -> None:
        rules = {"path": ".github/workflows/rule-enforcement.yml", "event": "pull_request"}
        runs = [{**rules, "id": 1, "status": "queued"}, {**rules, "id": 2, "status": "completed"}]
        queued = {"name": CHECK, "status": "queued", "conclusion": None}
        sleeps: list[int] = []
        failures = run_required_aggregator(
            CHECK, None, extra_checks=[queued], workflow_runs=runs, sleeps=sleeps
        )
        self.assertIn("Not decided yet, 1 workflow(s)", failures[0])
        self.assertEqual(sleeps, [])

    def test_a_switched_off_lane_is_not_waited_for(self) -> None:
        lane = ("Coverage GPU",)
        self.assertEqual(self.attempt("success", lane), [])
        self.assertTrue(self.attempt("success", lane, GPU_COVERAGE_ENABLED="true"))

    def test_merge_group_and_master_push_still_wait(self) -> None:
        for event in ("merge_group", "push"):
            with self.subTest(event=event):
                sleeps: list[int] = []
                queued = {"name": CHECK, "status": "queued", "conclusion": None}
                build = {"path": ".github/workflows/build.yml", "event": "pull_request"}
                failures = run_required_aggregator(
                    CHECK,
                    None,
                    event=event,
                    extra_checks=[queued],
                    workflow_runs=[{**build, "status": "in_progress"}],
                    sleeps=sleeps,
                )
                self.assertTrue(sleeps)
                self.assertFalse([text for text in failures if "Not decided yet" in text])


class RestartDecision(unittest.TestCase):
    def test_last_sibling_starts_the_aggregator_again(self) -> None:
        api = FakeApi([aggregator(), run(1, "build.yml")])
        self.assertIn("started aggregator run 50 again", restart(api))
        self.assertEqual(api.started(), [f"/repos/{REPO}/actions/runs/50/rerun"])

    def test_red_verdict_is_read_again_after_a_sibling_was_repeated(self) -> None:
        api = FakeApi([aggregator(), run(1, "build.yml")], steps=JUDGED)
        restart(api)
        self.assertEqual(len(api.started()), 1)

    def test_an_older_run_of_the_same_workflow_does_not_hold_the_head(self) -> None:
        old = run(1, "rule-enforcement.yml", status="queued", conclusion=None)
        api = FakeApi([aggregator(), run(2, "rule-enforcement.yml"), old])
        self.assertIn("started aggregator run 50 again", restart(api))
        newer = run(3, "rule-enforcement.yml", status="queued", conclusion=None)
        self.assertIn("still run", restart(FakeApi([aggregator(), newer, old])))

    def test_only_pull_request_runs_of_the_head_are_read(self) -> None:
        api = FakeApi([aggregator(), run(1, "build.yml")])
        restart(api)
        reads = [path for _, path in api.calls if "/actions/runs?" in path]
        self.assertTrue(reads)
        for path in reads:
            self.assertIn(f"head_sha={SHA}&event=pull_request&", path)

    def test_only_the_newest_aggregator_run_is_started(self) -> None:
        api = FakeApi([aggregator(50), aggregator(70), aggregator(60), run(1, "build.yml")])
        restart(api)
        self.assertEqual(api.started(), [f"/repos/{REPO}/actions/runs/70/rerun"])

    def test_an_older_sibling_run_that_started_last_holds_the_head(self) -> None:
        old = run(1, "build.yml", status="queued", conclusion=None, run_started_at=at(-8))
        api = FakeApi([aggregator(), old, run(2, "build.yml")])
        self.assertIn("1 workflow(s) still run", restart(api))

    def test_a_repeated_older_run_does_not_hide_the_newest(self) -> None:
        """The state of #3808: the older run was repeated later and is green."""
        for end in ("success", "failure"):
            for sweep in (False, True):
                with self.subTest(end=end, sweep=sweep):
                    old = aggregator(50, conclusion=end, run_started_at=at(-8))
                    api = FakeApi([old, aggregator(70), run(1, "build.yml")])
                    restart(api, sweep=sweep)
                    self.assertEqual(api.started(), [f"/repos/{REPO}/actions/runs/70/rerun"])

    def test_the_run_behind_a_drafts_run_is_not_started(self) -> None:
        """A new pass of the older run could not replace the draft's red result."""
        for sweep in (False, True):
            with self.subTest(sweep=sweep):
                api = FakeApi(
                    [aggregator(50), aggregator(70), run(1, "build.yml")],
                    run_steps={50: ended(), 70: DRAFT},
                )
                self.assertIn("edit the ready pull request", restart(api, sweep=sweep))
                self.assertEqual(api.started(), [])

    def test_newer_green_run_is_left_alone(self) -> None:
        api = FakeApi([aggregator(50), aggregator(70, conclusion="success"), run(1, "build.yml")])
        self.assertIn("ended as success", restart(api))
        self.assertEqual(api.started(), [])

    def test_runs_that_must_not_start(self) -> None:
        sibling = run(1, "build.yml")
        cases: dict[str, list[dict[str, object]]] = {
            "still run": [aggregator(), run(1, "build.yml", status="queued")],
            "no aggregator run": [sibling],
            "has not ended": [aggregator(status="in_progress", conclusion=None), sibling],
            "ended as action_required": [aggregator(conclusion="action_required"), sibling],
            "attempts": [aggregator(run_attempt=aggregator_restart.MAX_ATTEMPTS), sibling],
            "too old": [aggregator(created_at=at(-60 * 24 * 30)), sibling],
            "before the aggregator run began": [aggregator(run_started_at=at(-5)), sibling],
        }
        for reason, runs in cases.items():
            with self.subTest(reason=reason):
                api = FakeApi(runs)
                self.assertIn(reason, restart(api))
                self.assertEqual(api.started(), [])

    def test_head_must_be_current_open_and_ready(self) -> None:
        moved = [{"head": {"sha": "b" * 40}, "draft": False}]
        draft = [{"head": {"sha": SHA}, "draft": True}]
        for pulls in ([], moved, draft):
            with self.subTest(pulls=pulls):
                api = FakeApi([aggregator(), run(1, "build.yml")], pulls=pulls)
                self.assertIn("not the head of an open", restart(api))
                self.assertEqual(api.started(), [])

    def test_another_open_pull_request_with_the_commit_is_enough(self) -> None:
        moved = [{"head": {"sha": "b" * 40}, "draft": False}]
        for own_pulls in ([], moved):
            with self.subTest(own_pulls=own_pulls):
                api = FakeApi([aggregator(), run(1, "build.yml")], own_pulls=own_pulls)
                self.assertIn("started aggregator run 50 again", restart(api))
        gone = aggregator(head_repository=None)
        self.assertIn("started", restart(FakeApi([gone, run(1, "build.yml")])))

    def test_draft_block_is_left_alone(self) -> None:
        api = FakeApi([aggregator(), run(1, "build.yml")], steps=DRAFT)
        self.assertIn("draft", restart(api))
        self.assertEqual(api.started(), [])

    def test_sweep_starts_a_run_without_a_verdict_and_leaves_a_verdict(self) -> None:
        """A run that broke off before its verdict judged nothing (no step, cancelled step)."""
        verdict = aggregator_restart.VERDICT_STEP
        runs = [aggregator(run_started_at=at(-5)), run(1, "build.yml")]
        for steps in (ended(), {}, {verdict: "cancelled"}):
            with self.subTest(steps=steps):
                api = FakeApi(runs, steps=steps)
                restart(api, sweep=True)
                self.assertEqual(len(api.started()), 1)
        for steps in (JUDGED, {verdict: "failure"}):
            with self.subTest(steps=steps):
                api = FakeApi(runs, steps=steps)
                self.assertIn("has judged this head", restart(api, sweep=True))
                self.assertEqual(api.started(), [])


class SweepAndMain(unittest.TestCase):
    def main(self, api: FakeApi, **env: str) -> tuple[int, str]:
        out = io.StringIO()
        full = {"GITHUB_REPOSITORY": REPO, **dict.fromkeys(("GH_TOKEN",), "t"), **env}
        with (
            mock.patch.dict("os.environ", full, clear=True),
            mock.patch.object(ci_escalate, "api_call", return_value=api),
            mock.patch.object(aggregator_restart, "MAX_AGE", timedelta(days=36500)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            return aggregator_restart.main(), out.getvalue()

    @staticmethod
    def pulls(count: int) -> list[dict[str, Any]]:
        return [
            {"number": 3000 + index, "head": {"sha": f"{index:040x}"}, "draft": False}
            for index in range(count)
        ]

    def sweep(self, pulls: object, hour: int = 0) -> list[str]:
        with contextlib.redirect_stdout(io.StringIO()):
            return aggregator_restart.sweep_heads(
                FakeApi([], pulls=pulls), REPO, NOW + timedelta(hours=hour)
            )

    def test_sweep_leaves_drafts_out(self) -> None:
        pulls = self.pulls(2)
        pulls[0]["draft"] = True
        self.assertEqual(self.sweep(pulls), [f"{1:040x}"])

    def test_sweep_reads_every_head_within_its_shares(self) -> None:
        pulls = self.pulls(95)
        shares = [self.sweep(pulls, hour) for hour in range(4)]
        self.assertEqual(
            sorted(sha for share in shares for sha in share),
            [pull["head"]["sha"] for pull in pulls],
        )
        self.assertLessEqual(max(map(len, shares)), aggregator_restart.SWEEP_SHARE)

    def test_a_changing_count_makes_no_head_miss_its_turn(self) -> None:
        few, many = self.pulls(70), self.pulls(95)
        for start in range(12):
            read = {
                sha
                for hour in range(start, start + 4)
                for sha in self.sweep(few if hour % 2 else many, hour)
            }
            self.assertLessEqual({pull["head"]["sha"] for pull in few}, read)

    def test_a_broken_answer_does_not_stop_the_other_heads(self) -> None:
        api = FakeApi([aggregator(), run(1, "build.yml")], broken="b" * 40)
        with contextlib.redirect_stdout(io.StringIO()):
            failed = aggregator_restart.restart_heads(
                api, REPO, ["b" * 40, SHA], sweep=True, now=NOW
            )
        self.assertEqual((failed, len(api.started())), (1, 1))
        code, text = self.main(FakeApi([], broken="/pulls?"))
        self.assertEqual(code, 1)
        self.assertIn("broken HTTP answer", text)

    def test_a_list_longer_than_the_page_budget_is_refused(self) -> None:
        full = ci_tier.MAX_PAGES * ci_tier.PAGE_SIZE
        for count in (250, full):
            found = aggregator_restart.open_pulls(FakeApi([], pulls=self.pulls(count)), REPO)
            self.assertEqual(found, self.pulls(count))
        code, text = self.main(FakeApi([], pulls=self.pulls(full + 1)))
        self.assertEqual(code, 1)
        self.assertIn(f"more than {full} entries", text)

    def test_sweep_refuses_an_answer_that_is_no_list(self) -> None:
        code, text = self.main(FakeApi([], pulls={"message": "no"}))
        self.assertEqual(code, 1)
        self.assertIn("not a list", text)

    def test_sweep_starts_a_head_without_a_verdict(self) -> None:
        pulls = [{"number": 1, "head": {"sha": SHA}, "draft": False}]
        api = FakeApi([aggregator(run_started_at=at(-5)), run(1, "build.yml")], pulls=pulls)
        self.assertEqual(self.main(api)[0], 0)
        self.assertEqual(len(api.started()), 1)

    def test_event_run_starts_the_head_and_a_refusal_fails(self) -> None:
        runs = [aggregator(), run(1, "build.yml")]
        code, _ = self.main(FakeApi(runs), HEAD_SHA=SHA)
        self.assertEqual(code, 0)
        code, text = self.main(FakeApi(runs, refuse_post=True), HEAD_SHA=SHA)
        self.assertEqual(code, 1)
        self.assertIn("1 of 1 heads failed", text)

    def test_missing_token_is_refused(self) -> None:
        self.assertEqual(self.main(FakeApi([]), GH_TOKEN="")[0], 2)


class WorkflowContract(unittest.TestCase):
    def setUp(self) -> None:
        text = (WORKFLOWS / "aggregator-restart.yml").read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(text)
        self.triggers = self.workflow[True]

    def test_every_pull_request_workflow_starts_the_check(self) -> None:
        names = {
            yaml.safe_load((WORKFLOWS / Path(path).name).read_text(encoding="utf-8"))["name"]
            for path in pr_workflows(WORKFLOWS)
        }
        listed = self.triggers["workflow_run"]["workflows"]
        self.assertEqual(sorted(listed), sorted(names))
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(self.triggers["workflow_run"]["types"], ["completed"])

    def test_job_runs_default_branch_code_with_one_write_permission(self) -> None:
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        job = self.workflow["jobs"]["restart"]
        self.assertEqual(
            job["permissions"], {"actions": "write", "contents": "read", "pull-requests": "read"}
        )
        self.assertNotIn("ref", job["steps"][0]["with"])
        self.assertNotIn("repository", job["steps"][0]["with"])
        for step in job["steps"]:
            self.assertNotIn("${{", step.get("run", ""))

    def test_one_group_per_head_and_an_hourly_sweep(self) -> None:
        """A shared group would drop a head; a cancelled run could leave one unread."""
        self.assertEqual(
            self.workflow["concurrency"],
            {
                "group": "aggregator-restart-${{ github.event.workflow_run.event }}-"
                "${{ github.event.workflow_run.head_sha || 'sweep' }}",
                "cancel-in-progress": False,
            },
        )
        ((entry),) = self.triggers["schedule"]
        self.assertRegex(entry["cron"], r"^[0-9]+ \* \* \* \*$")

    def test_job_starts_for_the_sweep_and_pull_request_runs_only(self) -> None:
        self.assertEqual(
            self.workflow["jobs"]["restart"]["if"],
            "github.event_name == 'schedule' || github.event.workflow_run.event == 'pull_request'",
        )

    def test_a_rerun_has_its_own_concurrency_group(self) -> None:
        text = (WORKFLOWS / "required-aggregator.yml").read_text(encoding="utf-8")
        group = yaml.safe_load(text)["concurrency"]["group"]
        self.assertTrue(
            group.endswith("${{ github.run_attempt != '1' && github.run_id || '' }}"), group
        )

    def test_step_names_match_the_aggregator(self) -> None:
        text = (WORKFLOWS / "required-aggregator.yml").read_text(encoding="utf-8")
        steps = yaml.safe_load(text)["jobs"]["aggregator"]["steps"]
        names = [step.get("name") for step in steps]
        self.assertIn(aggregator_restart.DRAFT_STEP, names)
        self.assertIn(aggregator_restart.VERDICT_STEP, names)
        self.assertEqual(names[-1], aggregator_restart.JUDGED_STEP)
        self.assertEqual(steps[-1]["if"], "failure() && steps.verdict.outputs.judged == 'true'")


if __name__ == "__main__":
    unittest.main()
