# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The plan-ci-impact composite action: skip notice, unknown key, and callers."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # no PyYAML stubs in the hook environment

from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
ACTION = ROOT / ".github/actions/plan-ci-impact/action.yml"
WORKFLOW = ROOT / ".github/workflows/tests-and-quality-gates.yml"
USES = "./.github/actions/plan-ci-impact"
LANE_ENV = {
    "golden_harness": "GOLDEN_HARNESS",
    "c_core": "C_CORE",
    "tiny_ai": "TINY_AI",
    "python": "PYTHON_LANE",
}
JOB_LANES = {
    "netflix-golden": "golden_harness",
    "compat-abi-parity": "golden_harness",
    "coverage": "golden_harness",
    "sanitizers": "c_core",
    "assertion-density": "c_core",
    "dnn": "tiny_ai",
    "python-package-tests": "python",
    "vmaf-tune-tests": "python",
}
PLANNER_ENV = {
    "EVENT_NAME": "${{ github.event_name }}",
    "BASE_SHA": "${{ github.event.pull_request.base.sha || "
    "github.event.merge_group.base_sha || github.event.before }}",
    "HEAD_SHA": "${{ github.event.pull_request.head.sha || github.sha }}",
}


def run_notice(lane_key: str, impacted: str) -> TextCommandResult:
    """Run the notice step for ``lane_key``; every other lane has the opposite value."""
    steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
    script = next(step["run"] for step in steps if step["id"] == "notice")
    other = "false" if impacted == "true" else "true"
    env = dict(os.environ, LANE_KEY=lane_key, LANE_LABEL="Some Lane", MODE="impact", REASON="r")
    env.update(dict.fromkeys(LANE_ENV.values(), other))
    if lane_key in LANE_ENV:
        env[LANE_ENV[lane_key]] = impacted
    return run_command(
        ["bash", "-euo", "pipefail", "-c", script],
        allowed_executables=["bash"],
        timeout_seconds=30,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class PlanCiImpactActionTests(unittest.TestCase):
    def test_a_lane_without_impact_prints_the_notice(self) -> None:
        for lane in LANE_ENV:
            with self.subTest(lane):
                result = run_notice(lane, "false")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    f"::notice::{lane} not impacted (mode=impact reason=r)", result.stdout
                )
                self.assertIn("Some Lane satisfied without running", result.stdout)

    def test_an_impacted_lane_prints_nothing(self) -> None:
        for lane in LANE_ENV:
            with self.subTest(lane):
                result = run_notice(lane, "true")
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_an_unknown_lane_key_fails(self) -> None:
        for lane in ("", "docs", "GOLDEN_HARNESS"):
            with self.subTest(lane):
                result = run_notice(lane, "false")
                self.assertEqual(result.returncode, 1)
                self.assertIn("unknown lane key", result.stderr)

    def test_each_job_names_the_lane_that_gates_its_steps(self) -> None:
        """A wrong key would print the notice of another lane."""
        jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
        lanes = {}
        for name, job in jobs.items():
            calls = [step for step in job.get("steps", []) if step.get("uses") == USES]
            if not calls:
                continue
            lanes[name] = calls[0]["with"]["lane_key"]
            with self.subTest(name):
                self.assertEqual([step.get("id") for step in calls], ["impact"])
                used = set(re.findall(r"steps\.impact\.outputs\.(\w+)", str(job)))
                self.assertIn(lanes[name], used)
        self.assertEqual(lanes, JOB_LANES)

    def test_the_planner_compares_the_revisions_of_the_event(self) -> None:
        """A wrong base or head would plan the lanes of another change."""
        steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
        plan = next(step for step in steps if step["id"] == "plan")
        self.assertEqual(plan["env"], PLANNER_ENV)
        for flag, name in (("event", "EVENT_NAME"), ("base", "BASE_SHA"), ("head", "HEAD_SHA")):
            self.assertIn(f'--{flag} "${name}"', plan["run"])


if __name__ == "__main__":
    unittest.main()
