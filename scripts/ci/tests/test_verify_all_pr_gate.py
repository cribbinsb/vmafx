#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""The `Verify All` job publishes `make verify-all` evidence at the PR head.

Issue #3645: the repository asks every turn to run `make verify-all`, but a
reviewer or bot cannot read a log written on the contributor's host. The job
runs the same command through the pinned engine launcher, classifies the diff
with `praetorctl ci filter`, and uploads the log and a sha256 receipt even when
the command fails.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "standards-gate.yml"
BUILD_CONFIG = ROOT / "build-config.env"
JOB_ID = "verify-all"
HEAD = "a" * 40
SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def config_value(key: str) -> str:
    """Read a shell assignment from build-config.env."""
    for line in BUILD_CONFIG.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"{key} is not in build-config.env")


def load() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def job() -> dict[str, Any]:
    found: dict[str, Any] = load()["jobs"][JOB_ID]
    return found


def step(name: str) -> dict[str, Any]:
    return next(s for s in job()["steps"] if s.get("name") == name)


RUN_STEP = "Run make verify-all and keep its log"
RECEIPT_STEP = "Write the verify-all receipt"


def run_script(name: str, scratch: Path, path: str, **env: str) -> TextCommandResult:
    """Run the script of the step ``name`` as ``shell: bash`` does on a runner."""
    script = scratch / "step.sh"
    script.write_text(step(name)["run"], encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    return run_command(
        [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", str(script)],
        allowed_executables=(bash,),
        check=False,
        timeout_seconds=30,
        capture_output=True,
        text=True,
        env={
            "PATH": path,
            "HEAD_SHA": HEAD,
            "RUNNER_TEMP": str(scratch),
            "GITHUB_OUTPUT": str(scratch / "output.txt"),
            "GITHUB_STEP_SUMMARY": str(scratch / "summary.md"),
            **env,
        },
    )


def run_verify_step(
    scratch: Path, *, make_exit: int = 0, checked_out: str = HEAD, tee: str = ""
) -> tuple[int, str]:
    """Run the gate step with stand-ins; return its status and its exit_code output."""
    stubs = scratch / "bin"
    stubs.mkdir()
    bodies = {
        "git": f"echo {checked_out}",
        "make": f"echo gate output\nexit {make_exit}",
    }
    if tee:
        bodies["tee"] = tee
    for name, body in bodies.items():
        stub = stubs / name
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
    done = run_script(RUN_STEP, scratch, f"{stubs}{os.pathsep}{os.environ['PATH']}")
    output = scratch / "output.txt"
    written = output.read_text(encoding="utf-8") if output.exists() else ""
    return done.returncode, written.strip().removeprefix("exit_code=")


def write_receipt(
    scratch: Path, *, outcome: str, exit_code: str
) -> tuple[TextCommandResult, dict[str, str]]:
    """Run the receipt step for a finished or killed run and return the receipt fields."""
    env = {"OUTCOME": outcome, "EXIT_CODE": exit_code}
    done = run_script(RECEIPT_STEP, scratch, os.environ["PATH"], **env)
    receipt = scratch / "verify-all" / "verify-all-receipt.txt"
    if not receipt.exists():
        return done, {}
    lines = receipt.read_text(encoding="utf-8").splitlines()
    return done, dict(line.split("=", 1) for line in lines)


class VerifyAllPullRequestJob(unittest.TestCase):
    def test_it_runs_for_light_and_full_pull_requests(self) -> None:
        definition = job()
        self.assertEqual(definition["name"], "Verify All")
        self.assertEqual(definition["needs"], "tier")
        self.assertEqual(
            definition["if"],
            "github.event_name == 'pull_request' && "
            "(needs.tier.outputs.light == 'true' || needs.tier.outputs.full == 'true')",
        )
        self.assertEqual(definition["timeout-minutes"], 50)

    def test_it_checks_out_history_for_the_merge_base_filter(self) -> None:
        checkout = job()["steps"][0]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertEqual(checkout["with"]["ref"], "${{ github.event.pull_request.head.sha }}")
        self.assertFalse(checkout["with"]["persist-credentials"])

    def test_it_sets_up_go_and_node_before_verify_all(self) -> None:
        steps = job()["steps"]
        go = next(s for s in steps if s.get("name") == "Set up Go")
        node = next(s for s in steps if s.get("name") == "Set up Node")
        verify = next(s for s in steps if s.get("name") == RUN_STEP)
        self.assertEqual(go["with"]["go-version-file"], "go.mod")
        self.assertEqual(node["with"]["node-version"], config_value("NODE_VERSION"))
        self.assertEqual(
            node["with"]["cache-dependency-path"], "tools/markdownlint/package-lock.json"
        )
        self.assertLess(steps.index(go), steps.index(verify))
        self.assertLess(steps.index(node), steps.index(verify))

    def test_it_installs_the_engine_through_the_launcher(self) -> None:
        install = step("Install the pinned governance engine")
        self.assertEqual(install["run"], "sh .config/lefthook/engine.sh --print-path")
        rendered = yaml.safe_dump(job(), sort_keys=False)
        self.assertNotIn("go install", rendered)

    def test_it_classifies_the_diff_before_running_verify_all(self) -> None:
        filter_step = step("Classify the diff (HISS-18)")
        self.assertIn("sh .config/lefthook/engine.sh ci filter", filter_step["run"])
        self.assertIn("--env", filter_step["run"])
        self.assertEqual(filter_step["id"], "filter")
        self.assertEqual(
            filter_step["env"]["BASE_SHA"], "${{ github.event.pull_request.base.sha }}"
        )
        self.assertEqual(
            filter_step["env"]["HEAD_SHA"], "${{ github.event.pull_request.head.sha }}"
        )

        verify = step(RUN_STEP)
        self.assertEqual(verify["if"], "steps.filter.outputs.run_audit == 'true'")
        skip = step("No governance gate owed — verify-all skipped")
        self.assertEqual(skip["if"], "steps.filter.outputs.run_audit != 'true'")
        self.assertIn("only private session state changed", skip["run"])
        self.assertIn("GITHUB_STEP_SUMMARY", skip["run"])
        self.assertIn("make verify-all did not run", skip["run"])

    def test_it_runs_the_local_gate_and_keeps_its_log(self) -> None:
        verify = step(RUN_STEP)
        run = verify["run"]
        self.assertEqual(verify["env"]["HEAD_SHA"], "${{ github.event.pull_request.head.sha }}")
        self.assertIn('if [ "$(git rev-parse HEAD)" != "$HEAD_SHA" ]; then', run)
        self.assertNotIn("$GITHUB_SHA", run)
        self.assertIn("set -o pipefail", run)
        self.assertIn('make verify-all 2>&1 | tee "$log"', run)
        self.assertIn('statuses=("${PIPESTATUS[@]}")', run)
        self.assertIn("status=${statuses[0]}", run)
        self.assertIn("tee_status=${statuses[1]}", run)
        self.assertIn("status=$tee_status", run)
        self.assertIn('exit "$status"', run)
        self.assertEqual(verify["shell"], "bash")
        self.assertEqual(verify["timeout-minutes"], 25)

    def test_no_step_hides_a_failure(self) -> None:
        self.assertNotIn("continue-on-error", job())
        for step_definition in job()["steps"]:
            self.assertNotIn("continue-on-error", step_definition, step_definition.get("name"))

    def test_the_step_ends_with_the_status_of_make(self) -> None:
        for code in (0, 7):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as scratch:
                self.assertEqual(run_verify_step(Path(scratch), make_exit=code), (code, str(code)))
                log = (Path(scratch) / "verify-all" / "verify-all.log").read_bytes()
                self.assertEqual(log, b"gate output\n")

    def test_a_log_that_cannot_be_written_fails_a_passing_run(self) -> None:
        tee = "cat >/dev/null\nexit 5"
        for make_exit, expected in ((0, 5), (7, 7)):
            with self.subTest(make=make_exit), tempfile.TemporaryDirectory() as scratch:
                self.assertEqual(
                    run_verify_step(Path(scratch), make_exit=make_exit, tee=tee),
                    (expected, str(expected)),
                )

    def test_the_step_refuses_another_commit(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            status, exit_code = run_verify_step(Path(scratch), checked_out="b" * 40)
            self.assertEqual((status, exit_code), (2, ""))
            done, receipt = write_receipt(Path(scratch), outcome="failure", exit_code="none")
        self.assertEqual(done.returncode, 1)
        self.assertIn("did not start", done.stdout)
        self.assertEqual(receipt, {})

    def test_the_receipt_describes_a_finished_and_a_cut_off_run(self) -> None:
        """The runner kills the run at its time limit; the partial log still gets a receipt."""
        log = b"first line\ncut o"
        for outcome, exit_code in (("success", "0"), ("failure", "7"), ("failure", "none")):
            with self.subTest(code=exit_code), tempfile.TemporaryDirectory() as scratch:
                out = Path(scratch) / "verify-all"
                out.mkdir()
                (out / "verify-all.log").write_bytes(log)
                done, receipt = write_receipt(Path(scratch), outcome=outcome, exit_code=exit_code)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                expected = {
                    "command": "make verify-all",
                    "head": HEAD,
                    "outcome": outcome,
                    "exit_code": exit_code,
                    "log_sha256": hashlib.sha256(log).hexdigest(),
                    "log_lines": "1",
                }
                self.assertEqual(receipt, expected)
                self.assertEqual("partial" in done.stdout, exit_code == "none")
                summary = (Path(scratch) / "summary.md").read_text(encoding="utf-8")
                self.assertIn(f"`{outcome}`, exit `{exit_code}`", summary)
                self.assertIn(HEAD, summary)

    def test_the_receipt_step_runs_after_a_failed_or_cut_off_run(self) -> None:
        names = [s.get("name") for s in job()["steps"]]
        receipt = step(RECEIPT_STEP)
        self.assertEqual(receipt["if"], "always() && steps.verify.outcome != 'skipped'")
        self.assertEqual(
            receipt["env"],
            {
                "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
                "OUTCOME": "${{ steps.verify.outcome }}",
                "EXIT_CODE": "${{ steps.verify.outputs.exit_code || 'none' }}",
            },
        )
        self.assertEqual(names.index(RECEIPT_STEP), names.index(RUN_STEP) + 1)
        self.assertLess(names.index(RECEIPT_STEP), names.index("Upload verify-all log"))

    def test_the_step_limits_leave_time_for_the_receipt_and_the_upload(self) -> None:
        steps = job()["steps"]
        without = [s.get("name", s.get("uses")) for s in steps if "timeout-minutes" not in s]
        self.assertEqual(without, [], "a step without a limit can use up the job limit")
        self.assertLess(sum(s["timeout-minutes"] for s in steps), job()["timeout-minutes"])

    def test_it_uploads_the_log_and_receipt_even_on_failure(self) -> None:
        uploads = [s for s in job()["steps"] if "upload-artifact" in s.get("uses", "")]
        self.assertEqual(len(uploads), 2)
        for upload in uploads:
            self.assertIn("always()", upload["if"])
            self.assertIn("steps.verify.outcome != 'skipped'", upload["if"])
            # A rerun keeps the artifacts of the earlier attempt, and the
            # action refuses a second artifact of the same name in one run.
            self.assertEqual(
                upload["with"]["name"],
                "verify-all-${{ github.run_id }}-${{ github.run_attempt }}",
            )
            self.assertEqual(upload["with"]["if-no-files-found"], "error")
            paths = upload["with"]["path"]
            self.assertIn("verify-all/verify-all.log", paths)
            self.assertIn("verify-all/verify-all-receipt.txt", paths)
        github_upload = next(
            u for u in uploads if u["uses"].startswith("actions/upload-artifact@cf430e03")
        )
        self.assertNotIn("overwrite", github_upload["with"])

    def test_every_action_is_pinned_to_a_commit(self) -> None:
        for step_definition in job()["steps"]:
            uses = step_definition.get("uses")
            if uses:
                self.assertRegex(uses, SHA_PIN, uses)


if __name__ == "__main__":
    unittest.main()
