# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Train control regressions: real Git/Make, fixture-only GitHub (ADR-1244)."""

from __future__ import annotations

import ast
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import merge_train_guard as guard

from scripts.lib.safe_subprocess import CommandTimedOut

SQUASH_COMPOSER = guard.load_squash_composer()


class FixtureTrain(guard.Train):
    """Only the local fixture remote substitutes for GitHub."""

    def __init__(self, root: Path, state: Path) -> None:
        """Initialize in-memory GitHub metadata, checks, reviews, queue, and run fixtures."""
        super().__init__(root, state)
        self.metadata: dict[str, Any] = {}
        self.calls: list[tuple[str, ...]] = []
        self.api_calls: list[tuple[str, str]] = []
        self.checks = [{"name": "Required Checks Aggregator", "bucket": "pass", "state": "SUCCESS"}]
        self.review_items: list[dict[str, Any]] = []
        self.queue: list[dict[str, Any]] = []
        self.head_runs: list[dict[str, Any]] = []
        self.merge_group_runs: list[dict[str, Any]] = []
        self.in_progress_merge_group_runs: list[dict[str, Any]] = []
        self.run_jobs: dict[int, list[dict[str, Any]]] = {}
        self.fail_approve_ids: set[int] = set()
        self.enabled_switches: set[str] = set()
        self.fail_push = False
        self.fail_network = False

    def reviews(self, number: int) -> list[dict[str, Any]]:
        if self.fail_network:
            raise guard.Refused("fixture API unavailable")
        return list(self.review_items)

    def hardware_switches(self) -> set[str]:
        if self.fail_network:
            raise guard.Refused("fixture API unavailable")
        return set(self.enabled_switches)

    def queue_entries(self) -> list[dict[str, Any]]:
        if self.fail_network:
            raise guard.Refused("fixture API unavailable")
        return list(self.queue)

    def pr(self, number: int) -> dict[str, Any]:
        if self.fail_network:
            raise guard.Refused("fixture API unavailable")
        return {**self.metadata, "number": number}

    def gh(self, *args: str) -> str:
        self.calls.append(args)
        if args[:2] == ("pr", "checks"):
            return json.dumps(self.checks)
        if args[:2] == ("pr", "list"):
            return json.dumps([self.metadata])
        return ""

    def _runs_payload(self, endpoint: str) -> str | None:
        """Return fixture JSON for workflow-run and job GET endpoints, or None when unmatched."""
        if "/actions/runs?head_sha=" in endpoint:
            return json.dumps({"total_count": len(self.head_runs), "workflow_runs": self.head_runs})
        if "/actions/runs?event=merge_group&status=queued" in endpoint:
            return json.dumps(
                {
                    "total_count": len(self.merge_group_runs),
                    "workflow_runs": self.merge_group_runs,
                }
            )
        if "/actions/runs?event=merge_group&status=in_progress" in endpoint:
            return json.dumps(
                {
                    "total_count": len(self.in_progress_merge_group_runs),
                    "workflow_runs": self.in_progress_merge_group_runs,
                }
            )
        jobs_match = re.search(r"/actions/runs/(\d+)/jobs\?per_page=100$", endpoint)
        if jobs_match is not None:
            jobs = self.run_jobs.get(int(jobs_match.group(1)), [])
            return json.dumps({"total_count": len(jobs), "jobs": jobs})
        return None

    def gh_api(self, endpoint: str, *, method: str = "GET") -> str:
        """Serve fixture workflow-run listings and record approve POST requests."""
        if self.fail_network:
            raise guard.Refused("fixture API unavailable")
        self.api_calls.append((method, endpoint))
        if method == "GET":
            payload = self._runs_payload(endpoint)
            if payload is not None:
                return payload
        elif method == "POST" and endpoint.endswith("/approve"):
            run_id = int(endpoint.rsplit("/", 2)[1])
            if run_id in self.fail_approve_ids:
                raise guard.Refused(f"fixture approve failed for {run_id}")
            return "{}"
        raise AssertionError(f"unexpected gh_api call: {method} {endpoint}")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        if args[:2] == ("remote", "get-url"):
            return "https://github.com/vidiko/vmafx.git"
        if args[0] == "push" and self.fail_push:
            raise guard.Refused("fixture push rejected")
        result: str = super().git(*args, cwd=cwd)
        if args[0] == "push" and self.metadata:
            self.metadata["headRefOid"] = super().git("rev-parse", "HEAD", cwd=cwd)
        return result


# The engine wrapper reads its PRAETOR_REF pin from standards-gate.yml at the
# root it runs in, so the fixture links both.
ENGINE_FIXTURE_FILES = (".config/lefthook/engine.sh", ".github/workflows/standards-gate.yml")


class TrainContract(unittest.TestCase):
    def isolate_git_config(self) -> None:
        base = guard.environment
        isolated = patch.object(
            guard,
            "environment",
            side_effect=lambda: dict(
                base(),
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_AUTHOR_NAME="Train fixture",
                GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="Train fixture",
                GIT_COMMITTER_EMAIL="fixture@example.invalid",
            ),
        )
        isolated.start()
        self.addCleanup(isolated.stop)

    def setUp(self) -> None:
        """Build temporary Git repo with base/topic commits and initial state directory files."""
        self.isolate_git_config()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.state = self.directory / "state"
        self.state.mkdir()
        (self.state / "policy.json").write_text(
            json.dumps({"schema": 1, "protected_branches": [], "protected_worktrees": []})
        )
        (self.state / "hold.txt").write_text("")
        self.train = FixtureTrain(self.root, self.state)
        self.train.git("init", "--initial-branch=master")
        self.train.git("config", "core.hooksPath", "/dev/null")
        self.train.git("config", "commit.gpgsign", "false")
        (self.root / "Makefile").write_text(".PHONY: lint test\nlint test:\n\t@echo executed-$@\n")
        (self.root / ".gitignore").write_text("GNUmakefile\ncache/\n")
        real_root = Path(__file__).resolve().parents[3]
        if (real_root / ".pre-commit-config.yaml").is_file():
            (self.root / ".pre-commit-config.yaml").write_bytes(
                (real_root / ".pre-commit-config.yaml").read_bytes()
            )
        self.link_engine_files(real_root)
        self.train.git("add", ".")
        self.train.git("commit", "-m", "fixture base")
        self.train.git("checkout", "-b", "topic")
        (self.root / "topic.txt").write_text("topic\n")
        self.train.git("add", ".")
        self.train.git("commit", "-m", "fixture topic")
        self.head = self.train.git("rev-parse", "HEAD")
        self.train.git("checkout", "master")
        (self.root / "new-base.txt").write_text("new base\n")
        self.train.git("add", ".")
        self.train.git("commit", "-m", "fixture master moves")
        remote = self.directory / "remote.git"
        self.train.git("clone", "--bare", str(self.root), str(remote))
        self.train.git("remote", "add", "origin", str(remote))
        self.train.metadata = {
            "number": 1421,
            "title": "feat(core): fixture PR title",
            "body": "fixture body",
            "state": "OPEN",
            "isDraft": True,
            "baseRefName": "master",
            "headRefName": "topic",
            "headRefOid": self.head,
            "isCrossRepository": False,
            "autoMergeRequest": None,
            "mergeStateStatus": "CLEAN",
            "labels": [],
        }

    def link_engine_files(self, real_root: Path) -> None:
        """Link the engine wrapper and its pin file so the fixture resolves the pinned engine."""
        for relative in ENGINE_FIXTURE_FILES:
            if (real_root / relative).is_file():
                (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
                (self.root / relative).symlink_to(real_root / relative)

    def detached(self, name: str = "validation") -> Path:
        checkout = self.directory / name
        self.train.git("worktree", "add", "--detach", str(checkout), self.head)
        return checkout

    def test_guard_refuses_cross_repository_prs(self) -> None:
        field = "isCrossRepository"
        del self.train.metadata[field]
        for fields in ({field: True}, {}, {field: None}, {field: "false"}):
            with (
                self.subTest(fields=fields),
                patch.dict(self.train.metadata, fields),
                self.assertRaisesRegex(
                    guard.Refused, "cross-repository PRs require an explicit owner"
                ),
            ):
                self.train.guard(1421)

    def test_holds_and_nonmaster_apply_to_every_action(self) -> None:
        for condition in ("held", "stacked", "release", "paused", "protected"):
            for action in ("promote", "rebase", "arm", "merge"):
                with self.subTest(condition=condition, action=action):
                    (self.state / "hold.txt").write_text(
                        "1421 human hold\n" if condition == "held" else ""
                    )
                    self.train.metadata["baseRefName"] = (
                        "topic-parent" if condition == "stacked" else "master"
                    )
                    (self.state / "policy.json").write_text(
                        json.dumps(
                            {
                                "schema": 1,
                                "protected_branches": ["topic"] if condition == "protected" else [],
                                "protected_worktrees": [],
                            }
                        )
                    )
                    (self.state / "PAUSED").unlink(missing_ok=True)
                    if condition == "paused":
                        (self.state / "PAUSED").touch()
                    number = 1213 if condition == "release" else 1421
                    with self.assertRaises(guard.Refused):
                        if action in ("arm", "merge"):
                            self.train.merge(number, auto=action == "arm")
                        else:
                            getattr(self.train, action)(number)
                    self.assertFalse(self.train.calls)

    def test_active_branch_and_detached_agent_head_are_refused(self) -> None:
        owned = self.directory / "human-checkout"
        self.train.git("worktree", "add", str(owned), "topic")
        with self.assertRaisesRegex(guard.Refused, "another owner"):
            self.train.rebase(1421)
        self.train.git("worktree", "remove", str(owned))
        self.detached("agent-active")
        with self.assertRaisesRegex(guard.Refused, "another owner"):
            self.train.guard(1421)

    def test_missing_policy_hold_and_network_fail_closed(self) -> None:
        for filename in ("policy.json", "hold.txt"):
            path = self.state / filename
            original = path.read_bytes()
            path.unlink()
            with self.assertRaises(OSError):
                self.train.guard(1421)
            path.write_bytes(original)
        self.train.fail_network = True
        with self.assertRaises(guard.Refused):
            self.train.promote(1421)
        self.assertFalse(self.train.calls)

    def test_rejected_push_never_promotes_and_retains_checkout(self) -> None:
        self.train.fail_push = True
        with self.assertRaisesRegex(guard.Refused, "push rejected"):
            self.train.promote(1421)
        self.assertFalse(self.train.calls)
        self.assertEqual(len(list((self.state / "worktrees").glob("*/checkout"))), 1)
        with self.assertRaisesRegex(guard.Refused, "retained train checkout"):
            self.train.promote(1421)
        self.assertEqual(len(list((self.state / "worktrees").glob("*/checkout"))), 1)

    def test_conflict_never_promotes_and_retains_checkout(self) -> None:
        (self.root / "topic.txt").write_text("conflicting master\n")
        self.train.git("add", ".")
        self.train.git("commit", "-m", "fixture conflict")
        self.train.git("push", "origin", "master")
        self.train.metadata["headRefOid"] = self.head
        with self.assertRaises(guard.Refused):
            self.train.promote(1421)
        self.assertFalse(self.train.calls)
        self.assertEqual(len(list((self.state / "worktrees").glob("*/checkout"))), 1)

    def test_success_rebases_then_promotes_without_arming_or_foreign_cleanup(self) -> None:
        unknown = self.state / "worktrees" / "unknown"
        unknown.mkdir(parents=True)
        (unknown / "keep.txt").write_text("unknown evidence\n")
        shared_fetch_head = self.root / ".git" / "FETCH_HEAD"
        shared_fetch_head.write_text("unrelated actor's fetch metadata\n")
        self.train.promote(1421)
        self.assertNotEqual(self.train.metadata["headRefOid"], self.head)
        self.assertEqual(self.train.calls, [("pr", "ready", "1421")])
        self.assertTrue((unknown / "keep.txt").exists())
        self.assertFalse(list((self.state / "worktrees").glob("*/checkout")))
        self.assertEqual(shared_fetch_head.read_text(), "unrelated actor's fetch metadata\n")

    def test_full_make_commands_generate_receipt_and_scrub_make_injection(self) -> None:
        checkout = self.detached()
        alternate = self.directory / "override.mk"
        alternate.write_text("lint test:\n\t@false\n")
        with patch.dict(
            os.environ,
            {"MAKEFLAGS": "n", "MAKEFILES": str(alternate), "MAKEOVERRIDES": "lint=skip"},
        ):
            self.train.validate(1421, checkout)
        self.train.require_validation(self.head)
        receipt = json.loads((self.state / f"validated-{self.head}.json").read_text())
        for result in receipt["payload"]["results"]:
            self.assertIn(f"executed-{result['command'][1]}", Path(result["log"]).read_text())

    def test_failed_full_gate_and_changed_source_never_issue_receipt(self) -> None:
        checkout = self.detached()
        (checkout / "Makefile").write_text("lint:\n\t@false\ntest:\n\t@echo should-not-run\n")
        self.train.git("add", ".", cwd=checkout)
        self.train.git("commit", "-m", "fixture failed lint", cwd=checkout)
        self.train.metadata["headRefOid"] = self.train.git("rev-parse", "HEAD", cwd=checkout)
        with self.assertRaisesRegex(guard.Refused, "make lint failed"):
            self.train.validate(1421, checkout)
        self.assertFalse(list(self.state.glob("validated-*.json")))
        (checkout / "dirty.txt").write_text("unknown\n")
        with self.assertRaisesRegex(guard.Refused, "changes"):
            self.train.validate(1421, checkout)

    def test_ignored_makefile_override_cannot_fake_clean_gate(self) -> None:
        checkout = self.detached()
        (checkout / "GNUmakefile").write_text("lint test:\n\t@true\n")
        with self.assertRaises(guard.Refused):
            self.train.validate(1421, checkout)
        self.assertFalse(list(self.state.glob("validated-*.json")))

    def test_receipt_and_log_tampering_are_refused(self) -> None:
        self.train.validate(1421, self.detached())
        receipt_path = self.state / f"validated-{self.head}.json"
        original = receipt_path.read_bytes()
        receipt = json.loads(original)
        receipt["payload"]["completed_at"] = "handwritten"
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(guard.Refused, "not issued"):
            self.train.require_validation(self.head)
        receipt_path.write_bytes(original)
        Path(receipt["payload"]["results"][0]["log"]).write_text("replaced evidence")
        with self.assertRaisesRegex(guard.Refused, "changed"):
            self.train.require_validation(self.head)

    def test_absent_pending_failed_or_skipped_required_checks_never_arm(self) -> None:
        self.train.metadata["isDraft"] = False
        with patch.object(self.train, "require_validation"):
            for checks in (
                [],
                [{"name": "other", "bucket": "pass"}],
                *[
                    [{"name": "Required Checks Aggregator", "bucket": bucket}]
                    for bucket in ("pending", "fail", "skipping", "cancel")
                ],
            ):
                self.train.checks = checks
                with self.subTest(checks=checks), self.assertRaises(guard.Refused):
                    self.train.merge(1421, auto=True)
                self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_clean_merge_is_bound_to_validated_head_and_keeps_branch(self) -> None:
        """Prove clean merge carries formatted subject and body bound to validated head."""
        real_composer = guard.load_squash_composer()

        class StubSuccessComposer:
            """Stub squash composer returning successful check and delegating formatting."""

            @staticmethod
            def check_message(*args: Any, **kwargs: Any) -> tuple[int, str]:
                """Stub check returning success."""
                return 0, ""

            @staticmethod
            def subject(title: str, number: int) -> str:
                """Delegate subject formatting to real composer."""
                return cast(str, real_composer.subject(title, number))

            @staticmethod
            def body(body_text: str, identity: str) -> str:
                """Delegate body formatting to real composer."""
                return cast(str, real_composer.body(body_text, identity))

        self.train.validate(1421, self.detached())
        self.train.metadata["isDraft"] = False
        with patch.object(guard, "load_squash_composer", return_value=StubSuccessComposer()):
            self.train.merge(1421, auto=False)
        self.assertEqual(
            self.train.calls[-1],
            (
                "pr",
                "merge",
                "1421",
                "--squash",
                "--match-head-commit",
                self.head,
                "--subject",
                "feat(core): fixture PR title (#1421)",
                "--body",
                "Signed-off-by: lusoris <lusoris@proton.me>\n",
            ),
        )

    def test_merge_refused_when_stub_check_fails(self) -> None:
        """Prove merge is refused when squash message check fails using stub."""
        real_composer = guard.load_squash_composer()

        class StubRefuseComposer:
            """Stub squash composer returning check failure."""

            @staticmethod
            def check_message(*args: Any, **kwargs: Any) -> tuple[int, str]:
                """Stub check returning refusal."""
                return 1, "HISS-14 violation: stub"

            @staticmethod
            def subject(title: str, number: int) -> str:
                """Delegate subject formatting to real composer."""
                return cast(str, real_composer.subject(title, number))

            @staticmethod
            def body(body_text: str, identity: str) -> str:
                """Delegate body formatting to real composer."""
                return cast(str, real_composer.body(body_text, identity))

        self.train.validate(1421, self.detached())
        self.train.metadata["isDraft"] = False
        with patch.object(guard, "load_squash_composer", return_value=StubRefuseComposer()):
            with self.assertRaises(guard.Refused) as ctx:
                self.train.merge(1421, auto=False)
        self.assertIn("squash message check failed", str(ctx.exception))
        self.assertIn("HISS-14 violation: stub", str(ctx.exception))
        self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_merge_refused_when_pr_title_or_body_changes_during_check(self) -> None:
        """Prove merge is refused if PR title or body is mutated while check_message runs."""
        real_composer = guard.load_squash_composer()
        self.train.validate(1421, self.detached())
        self.train.metadata["isDraft"] = False

        def make_composer(target_field: str, target_val: str) -> type:
            class StubMutatingComposer:
                """Stub squash composer that mutates metadata during check_message."""

                @staticmethod
                def check_message(*args: Any, **kwargs: Any) -> tuple[int, str]:
                    self.train.metadata[target_field] = target_val
                    return 0, ""

                @staticmethod
                def subject(title: str, number: int) -> str:
                    return cast(str, real_composer.subject(title, number))

                @staticmethod
                def body(body_text: str, identity: str) -> str:
                    return cast(str, real_composer.body(body_text, identity))

            return StubMutatingComposer

        for field, new_val in (
            ("title", "feat(core): modified during check"),
            ("body", "modified body during check"),
        ):
            with self.subTest(field=field):
                self.train.calls.clear()
                self.train.metadata["title"] = "feat(core): fixture PR title"
                self.train.metadata["body"] = "fixture body"
                composer_cls = make_composer(field, new_val)
                with patch.object(guard, "load_squash_composer", return_value=composer_cls()):
                    with self.assertRaises(guard.Refused) as ctx:
                        self.train.merge(1421, auto=False)
                self.assertIn(
                    "PR title or body changed during squash message check",
                    str(ctx.exception),
                )
                self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_merge_refused_when_squash_message_check_fails(self) -> None:
        """Prove real engine refuses merge on breaking change without migration footer."""
        fixture_engine = SQUASH_COMPOSER.engine_available(self.root)
        self.assertEqual(
            fixture_engine,
            SQUASH_COMPOSER.engine_available(),
            "fixture root and repository root resolve the praetor engine differently",
        )
        if not fixture_engine:
            self.skipTest("praetor engine unavailable for the fixture root")
        self.train.validate(1421, self.detached())
        self.train.metadata["isDraft"] = False
        self.train.metadata["title"] = "feat(core)!: breaking change without migration"
        self.train.metadata["body"] = "This PR breaks things without a migration path."
        with self.assertRaises(guard.Refused) as ctx:
            self.train.merge(1421, auto=False)
        self.assertIn("squash message check failed", str(ctx.exception))
        self.assertIn("HISS-14 violation", str(ctx.exception))
        self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_head_change_or_new_hold_during_checks_prevents_merge(self) -> None:
        self.train.metadata["isDraft"] = False
        for change in ("head", "hold"):
            with self.subTest(change=change):
                (self.state / "hold.txt").write_text("")
                self.train.metadata["headRefOid"] = self.head

                def race(number: int, change: str = change) -> None:
                    if change == "head":
                        self.train.metadata["headRefOid"] = "f" * 40
                    else:
                        (self.state / "hold.txt").write_text("1421 newly held\n")

                with (
                    patch.object(self.train, "require_validation"),
                    patch.object(self.train, "require_checks", side_effect=race),
                    self.assertRaises(guard.Refused),
                ):
                    self.train.merge(1421, auto=False)
                self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_hold_label_refuses_every_action_guard_and_admit_fork(self) -> None:
        """Refuse mutating actions, guard, and admit_fork when PR carries hold in any case."""
        label_sets: tuple[list[dict[str, str]], ...] = (
            [{"name": "hold"}],
            [{"name": "Hold"}],
            [{"name": "dependencies"}, {"name": "HOLD"}],
        )
        expected = "PR #1421 carries the label hold"
        # Bounded by the three fixed case-variant label fixtures above.
        for labels in label_sets:
            with patch.dict(self.train.metadata, {"labels": labels}):
                # Bounded by the four fixed mutating train actions.
                for action in ("promote", "rebase", "arm", "merge"):
                    with (
                        self.subTest(labels=labels, action=action),
                        self.assertRaisesRegex(guard.Refused, expected),
                    ):
                        if action in ("arm", "merge"):
                            self.train.merge(1421, auto=action == "arm")
                        else:
                            getattr(self.train, action)(1421)
                    self.assertFalse(self.train.calls)
                with (
                    self.subTest(labels=labels, action="guard"),
                    self.assertRaisesRegex(guard.Refused, expected),
                ):
                    self.train.guard(1421)
                self.assertFalse(self.train.calls)
                with (
                    self.subTest(labels=labels, action="admit_fork"),
                    self.assertRaisesRegex(guard.Refused, expected),
                ):
                    self.train.admit_fork(1421, self.head)
                self.assertFalse(self.train.calls)

    def test_non_hold_labels_keep_pr_eligible(self) -> None:
        """Allow eligible PRs whose labels are empty or do not equal hold."""
        cases: tuple[list[dict[str, str]], ...] = (
            [],
            [{"name": "holdout"}],
            [{"name": "on-hold"}],
            [{"name": "dependencies", "color": "ededed"}],
        )
        # Bounded by the four fixed non-hold label fixtures above.
        for labels in cases:
            with self.subTest(labels=labels), patch.dict(self.train.metadata, {"labels": labels}):
                pr = self.train.guard(1421)
                self.assertEqual(pr["number"], 1421)

    def test_unreadable_labels_fail_closed(self) -> None:
        """Fail closed when PR labels are missing or malformed, making no GitHub CLI calls."""
        field = "labels"
        del self.train.metadata[field]
        cases: tuple[dict[str, Any], ...] = (
            {},
            {field: None},
            {field: "hold"},
            {field: {}},
            {field: ["hold"]},
            {field: [{}]},
            {field: [{"name": 3}]},
            {field: [{"name": ""}]},
            {field: [{"name": None}]},
        )
        # Bounded by the nine fixed missing or malformed label payloads above.
        for fields in cases:
            with self.subTest(fields=fields), patch.dict(self.train.metadata, fields):
                with self.assertRaisesRegex(guard.Refused, "PR labels are unreadable"):
                    self.train.guard(1421)
                with self.assertRaisesRegex(guard.Refused, "PR labels are unreadable"):
                    self.train.promote(1421)
                self.assertFalse(self.train.calls)

    def test_new_hold_label_during_checks_prevents_merge(self) -> None:
        """Refuse merge when the hold label appears while required checks are inspected."""
        self.train.metadata["isDraft"] = False

        def add_hold_label(number: int) -> None:
            """Simulate hold label added on GitHub during required-check polling."""
            self.train.metadata["labels"] = [*self.train.metadata["labels"], {"name": "hold"}]

        with (
            patch.object(self.train, "require_validation"),
            patch.object(self.train, "require_checks", side_effect=add_hold_label),
            self.assertRaisesRegex(guard.Refused, "PR #1421 carries the label hold"),
        ):
            self.train.merge(1421, auto=False)
        self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_failed_repeat_test_revokes_old_receipt_but_preserves_it(self) -> None:
        checkout = self.detached()
        (checkout / "Makefile").write_text(
            'lint:\n\t@echo lint-ran\ntest:\n\t@test -z "$$FAIL_GATE"\n'
        )
        self.train.git("add", ".", cwd=checkout)
        self.train.git("commit", "-m", "fixture test environment failure", cwd=checkout)
        head = self.train.git("rev-parse", "HEAD", cwd=checkout)
        self.train.metadata["headRefOid"] = head
        self.train.validate(1421, checkout)
        self.train.require_validation(head)
        with (
            patch.dict(os.environ, {"FAIL_GATE": "yes"}),
            self.assertRaisesRegex(guard.Refused, "make test failed"),
        ):
            self.train.validate(1421, checkout)
        self.assertFalse((self.state / f"validated-{head}.json").exists())
        self.assertEqual(len(list(self.state.glob("validation-*/previous-receipt.json"))), 1)

    def test_noncanonical_or_multiple_origin_urls_refused_before_fetch(self) -> None:
        original = self.train.git
        for urls in (
            "https://example.invalid/fork.git",
            "https://github.com/vidiko/vmafx.git\nhttps://example.invalid/fork.git",
        ):

            def git(*args: str, cwd: Path | None = None, urls: str = urls) -> str:
                if args[:2] == ("remote", "get-url"):
                    return urls
                self.assertNotEqual(args[0], "fetch")
                return original(*args, cwd=cwd)

            with (
                self.subTest(urls=urls),
                patch.object(self.train, "git", side_effect=git),
                self.assertRaisesRegex(guard.Refused, "canonical"),
            ):
                self.train.rebase(1421)

    def test_actual_nonzero_exit_including_gh_pending_never_succeeds(self) -> None:
        with self.assertRaisesRegex(guard.Refused, "failed \\(8\\)"):
            guard.execute([sys.executable, "-c", "raise SystemExit(8)"], self.root)

    def test_concurrent_actor_is_refused(self) -> None:
        with (
            self.train.mutation_lock(),
            self.assertRaises(guard.Refused),
            self.train.mutation_lock(),
        ):
            self.fail("lock should be exclusive")

    def test_cycle_is_read_only_and_refuses_previously_armed_ineligible_pr(self) -> None:
        self.train.cycle(False, 3)
        self.assertEqual(
            self.train.calls,
            [
                (
                    "pr",
                    "list",
                    "--state",
                    "open",
                    "--limit",
                    "1001",
                    "--json",
                    guard.INVENTORY_FIELDS,
                )
            ],
        )
        self.train.metadata["baseRefName"] = "stacked"
        self.train.metadata["autoMergeRequest"] = {"enabledAt": "fixture"}
        with self.assertRaisesRegex(guard.Refused, "owner must disarm"):
            self.train.cycle(True, 3)

    def test_cycle_reaches_same_repository_pr_after_full_fork_page(self) -> None:
        """The first 100 forks need no detail requests and cannot starve the next page."""
        rows = [dict(self.train.metadata, number=i + 1, isCrossRepository=True) for i in range(100)]
        rows.append(self.train.metadata)
        with (
            patch.object(self.train, "gh", return_value=json.dumps(rows)),
            patch.object(self.train, "guard", wraps=self.train.guard) as check,
            patch("builtins.print"),
        ):
            self.train.cycle(False, 3)
        check.assert_called_once_with(1421)

    def test_cycle_reports_all_armed_forks_before_mutation(self) -> None:
        """An armed fork on either page stops promotion without hiding the other one."""
        rows = [dict(self.train.metadata, number=i + 1, isCrossRepository=True) for i in range(101)]
        rows[0]["autoMergeRequest"] = {}
        rows[100]["autoMergeRequest"] = {}
        rows.insert(0, self.train.metadata)
        with (
            patch.object(self.train, "gh", return_value=json.dumps(rows)),
            patch.object(self.train, "promote") as promote,
            patch("builtins.print"),
            self.assertRaisesRegex(guard.Refused, "#1, #101.*owner must disarm"),
        ):
            self.train.cycle(True, 3)
        promote.assert_not_called()

    def test_cycle_lookup_failure_stops_all_actions(self) -> None:
        """An unreadable candidate makes the pass incomplete even after eligible work."""
        rows = [self.train.metadata, dict(self.train.metadata, number=1422)]
        for apply in (False, True):
            with (
                self.subTest(apply=apply),
                patch.object(self.train, "_open_inventory", return_value=rows),
                patch.object(self.train, "pr", side_effect=[rows[0], guard.Refused("offline")]),
                patch.object(self.train, "promote") as promote,
                patch.object(self.train, "merge") as merge,
                self.assertRaisesRegex(guard.Refused, "1422.*offline"),
            ):
                self.train.cycle(apply, 3)
            promote.assert_not_called()
            merge.assert_not_called()

    def test_cycle_warns_armed_owner_before_later_read_error(self) -> None:
        """A later bad response cannot bury the first disarm instruction."""
        fork = dict(self.train.metadata, number=1, isCrossRepository=True, autoMergeRequest={})
        with (
            patch.object(self.train, "_open_inventory", return_value=[fork, self.train.metadata]),
            patch.object(self.train, "pr", side_effect=ValueError("invalid response")),
            patch("builtins.print") as output,
            self.assertRaisesRegex((ValueError, guard.Refused), "invalid response"),
        ):
            self.train.cycle(True, 3)
        self.assertRegex(str(output.call_args_list), "#1.*owner must disarm")

    def test_cycle_refreshes_refused_auto_merge_before_apply(self) -> None:
        """Catch a fork armed after the first page without a per-fork query."""
        fork = dict(self.train.metadata, number=1, isCrossRepository=True)
        before = [self.train.metadata, fork]
        after = [self.train.metadata, dict(fork, autoMergeRequest={})]
        with (
            patch.object(self.train, "_open_inventory", side_effect=[before, after]),
            patch.object(self.train, "promote") as promote,
            self.assertRaisesRegex(guard.Refused, "#1.*owner must disarm"),
        ):
            self.train.cycle(True, 3)
        promote.assert_not_called()

    def test_cycle_inventory_bound_and_invalid_rows(self) -> None:
        """Validate the last row, the overflow sentinel and every field used for exclusion."""
        rows = [dict(self.train.metadata, number=i + 1) for i in range(guard.OPEN_PR_LIMIT)]
        with patch.object(self.train, "gh", return_value=json.dumps(rows)):
            self.assertEqual(len(self.train._open_inventory()), guard.OPEN_PR_LIMIT)
        missing = dict(self.train.metadata)
        del missing["autoMergeRequest"]
        overflow = dict(self.train.metadata, number=guard.OPEN_PR_LIMIT + 1)
        invalid = [[*rows, overflow], rows[:1] * 2, [None], [missing]]
        invalid += [
            [dict(self.train.metadata, number=True)],
            [dict(self.train.metadata, isCrossRepository=1)],
        ]
        for index, batch in enumerate(invalid):
            with (
                self.subTest(case=index),
                patch.object(self.train, "gh", return_value=json.dumps(batch)),
                patch.object(self.train, "guard") as check,
                self.assertRaises(guard.Refused),
            ):
                self.train.cycle(True, 3)
            check.assert_not_called()

    def test_mutating_cli_requires_explicit_apply(self) -> None:
        with patch.object(guard, "Train", return_value=self.train):
            for action in ("promote", "rebase", "arm", "merge", "validate"):
                self.assertEqual(guard.main([action, "1421", "--state-dir", str(self.state)]), 1)
        self.assertFalse(self.train.calls)

    def test_load_squash_composer_finds_sibling_in_installed_layout(self) -> None:
        """Prove loader imports sibling squash_message module when in installed release layout."""
        installed_dir = self.directory / "installed_release"
        installed_dir.mkdir()
        fake_guard = installed_dir / "merge_train_guard.py"
        fake_guard.touch()
        fake_composer = installed_dir / "squash_message.py"
        fake_composer.write_text("MARKER = 'installed_sibling'\n")
        with patch.object(guard, "__file__", str(fake_guard)):
            mod = guard.load_squash_composer()
            self.assertEqual(getattr(mod, "MARKER", None), "installed_sibling")

    def test_load_squash_composer_neither_path_exists_raises_refused(self) -> None:
        """Prove loader raises Refused instead of OSError when no composer file exists on disk."""
        isolated_dir = self.directory / "isolated_dir"
        isolated_dir.mkdir()
        fake_guard = isolated_dir / "merge_train_guard.py"
        fake_guard.touch()
        with patch.object(guard, "__file__", str(fake_guard)):
            with self.assertRaises(guard.Refused) as ctx:
                guard.load_squash_composer()
            self.assertNotIsInstance(ctx.exception, OSError)
            self.assertIn("cannot load squash_message module", str(ctx.exception))

    def test_load_squash_composer_import_error_includes_cause_in_refused(self) -> None:
        """Prove load failure preserves the underlying exception in the Refused message."""
        failed_dir = self.directory / "import_error_layout"
        failed_dir.mkdir()
        fake_guard = failed_dir / "merge_train_guard.py"
        fake_guard.touch()
        fake_composer = failed_dir / "squash_message.py"
        fake_composer.write_text("raise ImportError(\"No module named 'yaml'\")\n")
        with patch.object(guard, "__file__", str(fake_guard)):
            with self.assertRaises(guard.Refused) as ctx:
                guard.load_squash_composer()
            self.assertIn("cannot load squash_message module", str(ctx.exception))
            self.assertIn("No module named 'yaml'", str(ctx.exception))
            self.assertIn("ImportError", str(ctx.exception))

    def test_merge_passes_repo_root_to_composer_check_message(self) -> None:
        """Prove merge forwards train repository root Path to composer check_message invocation."""
        real_composer = guard.load_squash_composer()
        recorded: dict[str, Any] = {}

        class StubRecordingComposer:
            @staticmethod
            def check_message(*args: Any, **kwargs: Any) -> tuple[int, str]:
                recorded.update(kwargs)
                return 0, ""

            @staticmethod
            def subject(title: str, number: int) -> str:
                return cast(str, real_composer.subject(title, number))

            @staticmethod
            def body(body_text: str, identity: str) -> str:
                return cast(str, real_composer.body(body_text, identity))

        self.train.validate(1421, self.detached())
        self.train.metadata["isDraft"] = False
        with patch.object(guard, "load_squash_composer", return_value=StubRecordingComposer()):
            self.train.merge(1421, auto=False)
        self.assertEqual(recorded.get("repo_root"), self.train.root)

    def test_python310_grammar_floor(self) -> None:
        """Prove merge train scripts parse successfully under Python 3.10 syntax grammar."""
        repo_root = Path(__file__).resolve().parents[3]
        files = (
            repo_root / "scripts/dev/merge_train_guard.py",
            repo_root / "scripts/dev/install_merge_train_guard.py",
            repo_root / "scripts/ci/squash_message.py",
        )
        for path in files:
            with self.subTest(file=path.name):
                src = path.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=str(path), feature_version=(3, 10))
                self.assertIsNotNone(tree)

    def write_fork_policy(self, reviewers: Any = ("alice", "bob")) -> None:
        policy: dict[str, Any] = {
            "schema": 1,
            "protected_branches": [],
            "protected_worktrees": [],
        }
        if reviewers is not None:
            policy["fork_reviewers"] = (
                list(reviewers) if isinstance(reviewers, tuple) else reviewers
            )
        (self.state / "policy.json").write_text(json.dumps(policy))

    def configure_fork_pr(self, reviewers: Any = ("alice", "bob")) -> None:
        self.write_fork_policy(reviewers)
        self.train.metadata["isDraft"] = False
        self.train.metadata["isCrossRepository"] = True
        self.train.metadata["mergeStateStatus"] = "CLEAN"
        self.train.metadata["autoMergeRequest"] = None

    @staticmethod
    def stub_composer(code: int = 0, output: str = "") -> Any:
        class StubComposer:
            @staticmethod
            def check_message(*args: Any, **kwargs: Any) -> tuple[int, str]:
                return code, output

        return StubComposer()

    @staticmethod
    def review_record(
        login: str,
        state: str,
        oid: str,
        submitted_at: str = "2026-11-22T01:00:00Z",
    ) -> dict[str, Any]:
        return {
            "author": {"login": login},
            "state": state,
            "submittedAt": submitted_at,
            "commit": {"oid": oid},
        }

    def test_admit_fork_refuses_unreviewed_head(self) -> None:
        self.configure_fork_pr()
        self.train.review_items = []
        with (
            patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
            self.assertRaisesRegex(guard.Refused, "approval"),
        ):
            self.train.admit_fork(1421, self.head)
        self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))

    def test_admit_fork_refuses_older_head_mismatch_and_outside_reviewer(self) -> None:
        self.configure_fork_pr(("alice",))
        older = "a" * 40
        other = "b" * 40
        cases = (
            ([self.review_record("alice", "APPROVED", older)], self.head, "approval"),
            ([self.review_record("alice", "APPROVED", other)], other, "reviewed head"),
            ([self.review_record("mallory", "APPROVED", self.head)], self.head, "approval"),
        )
        for items, reviewed_head, pattern in cases:
            self.train.review_items = items
            with (
                self.subTest(pattern=pattern, reviewed_head=reviewed_head),
                patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
                self.assertRaisesRegex(guard.Refused, pattern),
            ):
                self.train.admit_fork(1421, reviewed_head)

    def test_admit_fork_decisive_reviews_and_trailing_comment(self) -> None:
        self.configure_fork_pr(("alice", "bob"))
        negative_sets = (
            [
                self.review_record("alice", "APPROVED", self.head, "2026-11-22T01:00:00Z"),
                self.review_record("bob", "CHANGES_REQUESTED", self.head, "2026-11-22T01:05:00Z"),
            ],
            [self.review_record("alice", "DISMISSED", self.head, "2026-11-22T01:00:00Z")],
            [
                self.review_record("alice", "APPROVED", self.head, "2026-11-22T01:00:00Z"),
                self.review_record("alice", "DISMISSED", self.head, "2026-11-22T01:10:00Z"),
            ],
        )
        for items in negative_sets:
            self.train.review_items = items
            with (
                self.subTest(states=[item["state"] for item in items]),
                patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
                self.assertRaises(guard.Refused),
            ):
                self.train.admit_fork(1421, self.head)
        self.train.review_items = [
            self.review_record("alice", "APPROVED", self.head, "2026-11-22T01:00:00Z"),
            self.review_record("alice", "COMMENTED", "c" * 40, "2026-11-22T02:00:00Z"),
        ]
        with patch.object(guard, "load_squash_composer", return_value=self.stub_composer()):
            receipt = self.train.admit_fork(1421, self.head)
        self.assertEqual(receipt["reviewer"], "alice")
        self.assertEqual(receipt["submitted_at"], "2026-11-22T01:00:00Z")

    def test_admit_fork_refuses_absent_empty_or_invalid_fork_reviewers(self) -> None:
        self.configure_fork_pr()
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        for bad_policy in (None, [], "alice", [""], [123]):
            self.write_fork_policy(bad_policy)
            with (
                self.subTest(fork_reviewers=bad_policy),
                patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
                self.assertRaisesRegex(guard.Refused, "fork_reviewers"),
            ):
                self.train.admit_fork(1421, self.head)
        (self.state / "policy.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "protected_branches": [],
                    "protected_worktrees": [],
                    "fork_reviewers": None,
                }
            )
        )
        with self.assertRaisesRegex(guard.Refused, "invalid train policy: fork_reviewers"):
            self.train.policy()

    def test_admit_fork_refuses_in_repo_held_paused_and_draft(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        self.train.metadata["isCrossRepository"] = False
        with self.assertRaisesRegex(guard.Refused, "merge-train actions"):
            self.train.admit_fork(1421, self.head)
        self.train.metadata["isCrossRepository"] = True
        self.train.metadata["isDraft"] = True
        with self.assertRaisesRegex(guard.Refused, "draft"):
            self.train.admit_fork(1421, self.head)
        self.train.metadata["isDraft"] = False
        (self.state / "hold.txt").write_text("1421 held\n")
        with self.assertRaisesRegex(guard.Refused, "held"):
            self.train.admit_fork(1421, self.head)
        (self.state / "hold.txt").write_text("")
        with self.assertRaisesRegex(guard.Refused, "held"):
            self.train.admit_fork(1213, self.head)
        (self.state / "PAUSED").touch()
        with self.assertRaisesRegex(guard.Refused, "paused"):
            self.train.admit_fork(1421, self.head)

    def test_admit_fork_refuses_bad_checks_merge_states_and_squash_message(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        for merge_state in ("BEHIND", "BLOCKED", "DIRTY", "UNKNOWN"):
            self.train.metadata["mergeStateStatus"] = merge_state
            with (
                self.subTest(merge_state=merge_state),
                self.assertRaisesRegex(guard.Refused, "CLEAN"),
            ):
                self.train.admit_fork(1421, self.head)
        self.train.metadata["mergeStateStatus"] = "CLEAN"
        self.train.checks = [{"name": "Required Checks Aggregator", "bucket": "fail"}]
        with self.assertRaisesRegex(guard.Refused, "required checks"):
            self.train.admit_fork(1421, self.head)
        self.train.checks = [
            {"name": "Required Checks Aggregator", "bucket": "pass", "state": "SUCCESS"}
        ]
        with (
            patch.object(
                guard, "load_squash_composer", return_value=self.stub_composer(1, "bad subject")
            ),
            self.assertRaisesRegex(guard.Refused, "squash message check failed"),
        ):
            self.train.admit_fork(1421, self.head)

        class MutatingComposer:
            @staticmethod
            def check_message(*args: Any, **kwargs: Any) -> tuple[int, str]:
                self.train.metadata["title"] = "feat(core): mutated during check"
                return 0, ""

        with (
            patch.object(guard, "load_squash_composer", return_value=MutatingComposer()),
            self.assertRaisesRegex(guard.Refused, "changed during squash message check"),
        ):
            self.train.admit_fork(1421, self.head)

    def test_admit_fork_refuses_auto_merge_and_enabled_hardware_switch(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        self.train.metadata["autoMergeRequest"] = {"enabledAt": "2026-11-22T01:00:00Z"}
        with (
            patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
            self.assertRaisesRegex(guard.Refused, "owner must disable it"),
        ):
            self.train.admit_fork(1421, self.head)
        self.train.metadata["autoMergeRequest"] = None
        self.train.enabled_switches = {"SYCL_ARC_RUNNER_ENABLED"}
        with (
            patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
            self.assertRaisesRegex(guard.Refused, "SYCL_ARC_RUNNER_ENABLED"),
        ):
            self.train.admit_fork(1421, self.head)
        self.train.enabled_switches = {
            "GPU_COVERAGE_ENABLED",
            "SYCL_ARC_RUNNER_ENABLED",
        }
        with (
            patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
            self.assertRaisesRegex(
                guard.Refused,
                r"GPU_COVERAGE_ENABLED, SYCL_ARC_RUNNER_ENABLED",
            ),
        ):
            self.train.admit_fork(1421, self.head)
        self.train.enabled_switches = set()
        with patch.object(guard, "load_squash_composer", return_value=self.stub_composer()):
            receipt = self.train.admit_fork(1421, self.head)
        self.assertEqual(receipt["head"], self.head)

    @staticmethod
    def _variables_answer(**values: str) -> str:
        variables = [{"name": name, "value": value} for name, value in values.items()]
        return json.dumps({"total_count": len(variables), "variables": variables})

    def _switches_from(self, org: str, repo: str) -> set[str]:
        seen_argv: list[list[str]] = []

        def fake_execute(argv: list[str], cwd: Path) -> str:
            seen_argv.append(argv)
            return org if "/actions/organization-variables?" in argv[2] else repo

        with patch.object(guard, "execute", side_effect=fake_execute):
            enabled: set[str] = guard.Train(self.root, self.state).hardware_switches()
        self.assertEqual(
            sorted(argv[2].split("/actions/")[1] for argv in seen_argv),
            ["organization-variables?per_page=100", "variables?per_page=100"],
        )
        self.assertTrue(
            all(argv[:2] == ["gh", "api"] and "--repo" not in argv for argv in seen_argv)
        )
        return enabled

    def test_hardware_switches_parse_and_refuse(self) -> None:
        none = self._variables_answer()
        repo = self._variables_answer(
            SYCL_ARC_RUNNER_ENABLED=" true ", GPU_COVERAGE_ENABLED="false"
        )
        self.assertEqual(self._switches_from(none, repo), {"SYCL_ARC_RUNNER_ENABLED"})
        self.assertEqual(self._switches_from(none, none), set())
        org = self._variables_answer(GPU_COVERAGE_ENABLED="true", SYCL_ARC_RUNNER_ENABLED="true")
        self.assertEqual(self._switches_from(org, none), set(guard.HARDWARE_SWITCHES))
        self.assertEqual(self._switches_from(org, repo), {"SYCL_ARC_RUNNER_ENABLED"})
        bad_payloads = (
            "{}",
            json.dumps({"total_count": 3, "variables": []}),
            json.dumps({"total_count": 1, "variables": ["x"]}),
            *(json.dumps({"total_count": count, "variables": []}) for count in (False, -1)),
            json.dumps({"total_count": 0, "variables": [{"name": "X", "value": ""}]}),
            *(
                json.dumps({"total_count": 1, "variables": [record]})
                for record in (
                    {"value": "true"},
                    {"name": "", "value": "true"},
                    {"name": ["X"], "value": "true"},
                    {"name": "GPU_COVERAGE_ENABLED"},
                    {"name": "GPU_COVERAGE_ENABLED", "value": True},
                )
            ),
        )
        for payload in bad_payloads:
            for org_answer, repo_answer in ((payload, none), (none, payload)):
                with (
                    self.subTest(org=org_answer[:40], repo=repo_answer[:40]),
                    self.assertRaises(guard.Refused),
                ):
                    self._switches_from(org_answer, repo_answer)

    def test_hardware_switches_match_the_aggregator(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        workflow = (repo_root / ".github/workflows/required-aggregator.yml").read_text()
        found = set(re.findall(r"switchName: '([A-Z_]+)'", workflow))
        self.assertEqual(found, set(guard.HARDWARE_SWITCHES))

    def test_admit_fork_rechecks_eligibility_after_squash_message(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        original_metadata = self.train.metadata.copy()
        cases: tuple[tuple[dict[str, Any], str | None, str], ...] = (
            ({"autoMergeRequest": {}}, None, "owner must disable it"),
            ({"isDraft": True}, None, "draft PRs cannot be admitted"),
            ({"mergeStateStatus": "BLOCKED"}, None, "expected CLEAN"),
            ({"state": "CLOSED"}, None, "only open PRs targeting master"),
            ({"baseRefName": "other"}, None, "only open PRs targeting master"),
            ({"headRefOid": "d" * 40}, None, "head changed during squash message check"),
            ({}, "hold.txt", "PR #1421 is held"),
            ({}, "PAUSED", "train is paused"),
        )
        for changes, state_file, reason in cases:
            self.train.metadata = original_metadata.copy()
            (self.state / "hold.txt").write_text("")

            def check_message(
                *_args: Any,
                changes: dict[str, Any] = changes,
                state_file: str | None = state_file,
            ) -> None:
                self.train.metadata.update(changes)
                if state_file:
                    (self.state / state_file).write_text("1421 newly held\n")

            with (
                self.subTest(reason=reason, changes=changes),
                patch.object(self.train, "_check_squash_message", side_effect=check_message),
                self.assertRaisesRegex(guard.Refused, reason),
            ):
                self.train.admit_fork(1421, self.head)

    def test_admit_fork_rechecks_required_checks_after_squash_message(self) -> None:
        cases: tuple[tuple[list[dict[str, Any]], str], ...] = (
            ([{"name": "Required Checks Aggregator", "bucket": "fail"}], "not eligible"),
            ([{"name": "Required Checks Aggregator", "bucket": "pending"}], "not eligible"),
            ([], "required checks are absent"),
        )
        for checks, reason in cases:
            self.train.checks = [
                {"name": "Required Checks Aggregator", "bucket": "pass", "state": "SUCCESS"}
            ]
            self.configure_fork_pr(("alice",))
            self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]

            def check_message(*_args: Any, checks: list[dict[str, Any]] = checks) -> None:
                self.train.checks = checks

            with (
                self.subTest(reason=reason, checks=checks),
                patch.object(self.train, "_check_squash_message", side_effect=check_message),
                self.assertRaisesRegex(guard.Refused, reason),
            ):
                self.train.admit_fork(1421, self.head)

    def test_admit_fork_uses_final_policy_and_reviews(self) -> None:
        for reviewers in ((), ("bob",)):
            with self.subTest(reviewers=reviewers):
                self.configure_fork_pr(("alice",))
                self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
                with (
                    patch.object(
                        self.train,
                        "_check_squash_message",
                        side_effect=lambda *_args, chosen=reviewers: self.write_fork_policy(chosen),
                    ),
                    self.assertRaises(guard.Refused) as error,
                ):
                    self.train.admit_fork(1421, self.head)
                if not reviewers:
                    self.assertIn("fork_reviewers must be non-empty", str(error.exception))

        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        final_time = "2026-11-22T02:00:00Z"

        def check_message(*_args: Any) -> None:
            self.write_fork_policy(("bob",))
            self.train.review_items.append(
                self.review_record("bob", "APPROVED", self.head, final_time)
            )

        with patch.object(self.train, "_check_squash_message", side_effect=check_message):
            receipt = self.train.admit_fork(1421, self.head)
        self.assertEqual((receipt["reviewer"], receipt["submitted_at"]), ("bob", final_time))

    def test_admit_fork_positive_receipt_never_merges_or_locks(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [
            self.review_record("alice", "APPROVED", self.head, "2026-11-22T01:30:00Z")
        ]
        with patch.object(guard, "load_squash_composer", return_value=self.stub_composer()):
            receipt = self.train.admit_fork(1421, self.head)
        self.assertEqual(
            receipt,
            {
                "number": 1421,
                "head": self.head,
                "reviewer": "alice",
                "submitted_at": "2026-11-22T01:30:00Z",
                "merge_state": "CLEAN",
                "checks": "pass",
            },
        )
        self.assertFalse(any(call[:2] == ("pr", "merge") for call in self.train.calls))
        self.assertFalse((self.state / "mutation.lock").exists())

    def test_admit_fork_cli_validation_and_json_output(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        bad_invocations = (
            ["admit-fork", "1421", "--state-dir", str(self.state)],
            ["admit-fork", "1421", "--reviewed-head", "not-a-sha", "--state-dir", str(self.state)],
            [
                "admit-fork",
                "1421",
                "--reviewed-head",
                self.head,
                "--apply",
                "--state-dir",
                str(self.state),
            ],
        )
        with (
            patch.object(guard, "Train", return_value=self.train),
            patch.object(guard, "load_squash_composer", return_value=self.stub_composer()),
        ):
            for argv in bad_invocations:
                stderr = io.StringIO()
                with self.subTest(argv=argv), redirect_stderr(stderr):
                    self.assertEqual(guard.main(argv), 1)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = guard.main(
                    [
                        "admit-fork",
                        "1421",
                        "--reviewed-head",
                        self.head,
                        "--state-dir",
                        str(self.state),
                    ]
                )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["head"], self.head)
        self.assertEqual(parsed["reviewer"], "alice")
        self.assertFalse((self.state / "mutation.lock").exists())

    def test_audit_queue_and_cli(self) -> None:
        self.configure_fork_pr(("alice",))
        self.train.review_items = [self.review_record("alice", "APPROVED", self.head)]
        moved = "d" * 40
        same_repo_entry = {
            "state": "QUEUED",
            "headCommit": {"oid": "e" * 40},
            "pullRequest": {"number": 1400, "isCrossRepository": False, "headRefOid": "f" * 40},
        }
        group_commit = "c" * 40
        valid_fork_entry = {
            "state": "QUEUED",
            "headCommit": {"oid": group_commit},
            "pullRequest": {"number": 1421, "isCrossRepository": True, "headRefOid": self.head},
        }
        moved_fork_entry = {
            "state": "QUEUED",
            "headCommit": {"oid": group_commit},
            "pullRequest": {"number": 1421, "isCrossRepository": True, "headRefOid": moved},
        }
        self.train.queue = [same_repo_entry, valid_fork_entry]
        self.assertEqual(self.train.audit_queue(), [])
        for head_commit in (None, "unavailable"):
            with self.subTest(head_commit=head_commit):
                self.train.queue = [dict(valid_fork_entry, headCommit=head_commit)]
                self.assertEqual(self.train.audit_queue(), [])
                self.train.queue = [dict(moved_fork_entry, headCommit=head_commit)]
                self.assertIn(f"on head {moved}", self.train.audit_queue()[0])
        self.train.queue = [same_repo_entry, valid_fork_entry]
        with patch.object(guard, "Train", return_value=self.train):
            clean_out = io.StringIO()
            with redirect_stdout(clean_out):
                self.assertEqual(guard.main(["queue-audit", "--state-dir", str(self.state)]), 0)
            self.assertEqual(clean_out.getvalue().strip(), "queue audit: 0 problems")
            self.train.queue = [same_repo_entry, moved_fork_entry]
            problems = self.train.audit_queue()
            self.assertEqual(len(problems), 1)
            self.assertIn(f"on head {moved}", problems[0])
            problem_out = io.StringIO()
            with redirect_stdout(problem_out):
                self.assertEqual(guard.main(["queue-audit", "--state-dir", str(self.state)]), 1)
            self.assertEqual(problem_out.getvalue().splitlines(), problems)
        null_head_entry = {
            "state": "QUEUED",
            "headCommit": None,
            "pullRequest": {
                "number": 1421,
                "isCrossRepository": True,
                "headRefOid": self.head,
            },
        }
        self.train.review_items = []
        self.train.queue = [null_head_entry]
        null_problems = self.train.audit_queue()
        self.assertEqual(len(null_problems), 1)

    def _queue_node(self) -> dict[str, object]:
        return {
            "state": "QUEUED",
            "headCommit": {"oid": self.head},
            "pullRequest": {"number": 1421, "isCrossRepository": True, "headRefOid": self.head},
        }

    @staticmethod
    def _queue_graphql(*nodes: object) -> str:
        return json.dumps(
            {"data": {"repository": {"mergeQueue": {"entries": {"nodes": list(nodes)}}}}}
        )

    def test_queue_entries_parse_and_accept_a_null_head_commit(self) -> None:
        real_train = guard.Train(self.root, self.state)
        node = self._queue_node()
        seen_argv: list[list[str]] = []

        def fake_execute(argv: list[str], cwd: Path) -> str:
            seen_argv.append(argv)
            return self._queue_graphql(node, {**node, "headCommit": None})

        with patch.object(guard, "execute", side_effect=fake_execute):
            entries = real_train.queue_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual(seen_argv[0][:3], ["gh", "api", "graphql"])
        self.assertNotIn("--repo", seen_argv[0])
        self.assertNotIn("headCommit", seen_argv[0][-1])
        with patch.object(guard, "execute", return_value=self._queue_graphql(node)):
            self.assertEqual(len(real_train.queue_entries()), 1)

    def test_queue_entries_and_reviews_refuse_malformed_answers(self) -> None:
        real_train = guard.Train(self.root, self.state)
        node = self._queue_node()
        bad_payloads = (
            self._queue_graphql({**node, "pullRequest": None}),
            "{}",
            '{"errors":[{"message":"denied"}]}',
            '{"data":{"repository":{}}}',
        )
        for bad_graphql in bad_payloads:
            with (
                self.subTest(payload=bad_graphql[:60]),
                patch.object(guard, "execute", return_value=bad_graphql),
                self.assertRaises(guard.Refused),
            ):
                real_train.queue_entries()
        for bad_reviews in ("{}", '{"reviews":"bad"}'):
            with (
                self.subTest(reviews=bad_reviews),
                patch.object(real_train, "gh", return_value=bad_reviews),
                self.assertRaises(guard.Refused),
            ):
                real_train.reviews(1421)

    @staticmethod
    def _run_record(
        run_id: int,
        head_sha: str,
        conclusion: str | None = "action_required",
        created_at: str = "2026-12-12T21:45:00Z",
    ) -> dict[str, Any]:
        """Build a GitHub Actions workflow_runs entry fixture."""
        return {
            "id": run_id,
            "head_sha": head_sha,
            "status": "action_required" if conclusion == "action_required" else "completed",
            "conclusion": conclusion,
            "created_at": created_at,
        }

    @staticmethod
    def _job_record(
        job_id: int,
        status: str = "queued",
        created_at: str = "2026-12-12T21:45:00Z",
    ) -> dict[str, Any]:
        """Build a GitHub Actions workflow run job entry fixture."""
        return {
            "id": job_id,
            "status": status,
            "conclusion": "success" if status == "completed" else None,
            "created_at": created_at,
        }

    def _approve_posts(self) -> list[str]:
        """Return recorded POST endpoints from fixture gh_api calls."""
        return [endpoint for method, endpoint in self.train.api_calls if method == "POST"]

    def test_approve_fork_runs_positive_approves_only_action_required_on_reviewed_head(
        self,
    ) -> None:
        """Approve only action_required runs on the reviewed head when queue is unstarved."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.merge_group_runs = []
        self.train.head_runs = [
            self._run_record(1001, self.head, "action_required"),
            self._run_record(1002, "b" * 40, "action_required"),
            self._run_record(1003, self.head, "success"),
            self._run_record(1004, self.head, None),
            self._run_record(1005, self.head, "action_required"),
        ]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._approve_posts(),
            [
                "repos/vidiko/vmafx/actions/runs/1001/approve",
                "repos/vidiko/vmafx/actions/runs/1005/approve",
            ],
        )
        self.assertIn("selected=2 approved=2 failed=0", stdout.getvalue())

    def test_approve_fork_runs_negative_refuses_when_merge_group_starved(self) -> None:
        """Refuse --apply with zero approvals when a merge_group run waited 31 minutes."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.merge_group_runs = [
            self._run_record(2002, "c" * 40, None, "2026-12-12T21:50:00Z"),
            self._run_record(2001, "d" * 40, None, "2026-12-12T21:29:00Z"),
        ]
        with self.assertRaises(guard.Refused) as ctx:
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertIn("2001", str(ctx.exception))
        self.assertIn("31m 0s", str(ctx.exception))
        self.assertEqual(self._approve_posts(), [])

    def test_approve_fork_runs_readonly_plan_and_starvation_exit_codes(self) -> None:
        """Print plan and starvation state without --apply, returning 1 when starved else 0."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.merge_group_runs = [
            self._run_record(2001, "d" * 40, None, "2026-12-12T21:40:00Z")
        ]
        ok_out = io.StringIO()
        with redirect_stdout(ok_out):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=False, now=now), 0)
        self.assertIn("plan approve=1 runs=[1001]; merge_queue=ok (queued=1)", ok_out.getvalue())
        self.train.merge_group_runs = [
            self._run_record(2001, "d" * 40, None, "2026-12-12T21:29:00Z")
        ]
        starved_out = io.StringIO()
        with redirect_stdout(starved_out):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=False, now=now), 1)
        self.assertIn("2001", starved_out.getvalue())
        self.assertIn("31m 0s", starved_out.getvalue())
        self.assertEqual(self._approve_posts(), [])
        self.assertFalse((self.state / "mutation.lock").exists())

    def test_approve_fork_runs_boundary_thirty_minutes_and_page_limit(self) -> None:
        """Allow exactly 30m queue age, refuse 30m+1s, and refuse full 100-run pages."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.merge_group_runs = [
            self._run_record(3001, "c" * 40, None, "2026-12-12T21:30:00Z")
        ]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=True, now=now), 0)
        self.assertEqual(self._approve_posts(), ["repos/vidiko/vmafx/actions/runs/1001/approve"])

        self.train.api_calls.clear()
        self.train.merge_group_runs = [
            self._run_record(3002, "c" * 40, None, "2026-12-12T21:29:59Z")
        ]
        with self.assertRaises(guard.Refused) as ctx:
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertIn("3002", str(ctx.exception))
        self.assertIn("30m 1s", str(ctx.exception))
        self.assertEqual(self._approve_posts(), [])

        self.train.merge_group_runs = []
        self.train.head_runs = [
            self._run_record(4000 + idx, self.head, "success")
            for idx in range(guard.INVENTORY_LIMIT)
        ]
        with self.assertRaisesRegex(guard.Refused, "incomplete"):
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.merge_group_runs = [
            self._run_record(5000 + idx, "c" * 40, None, "2026-12-12T21:59:00Z")
            for idx in range(guard.INVENTORY_LIMIT)
        ]
        with self.assertRaisesRegex(guard.Refused, "incomplete"):
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)

    def test_approve_fork_runs_head_moved_and_ineligible_pr_refused_before_listing(self) -> None:
        """Refuse moved head, bad SHA, same-repo PR, and holds before listing any runs."""
        self.configure_fork_pr()
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        stale_head = "e" * 40
        with self.assertRaisesRegex(guard.Refused, "PR head changed"):
            self.train.approve_fork_runs(1421, stale_head, apply=True)
        self.assertEqual(self.train.api_calls, [])
        with self.assertRaisesRegex(guard.Refused, "40-character lowercase hex SHA"):
            self.train.approve_fork_runs(1421, "not-a-sha", apply=True)
        self.train.metadata["isCrossRepository"] = False
        with self.assertRaisesRegex(guard.Refused, "cross-repository"):
            self.train.approve_fork_runs(1421, self.head, apply=True)
        self.train.metadata["isCrossRepository"] = True
        with (
            patch.dict(self.train.metadata, {"labels": [{"name": "Hold"}]}),
            self.assertRaisesRegex(guard.Refused, "carries the label hold"),
        ):
            self.train.approve_fork_runs(1421, self.head, apply=True)
        self.assertEqual(self.train.api_calls, [])

    def test_approve_fork_runs_cli_validation_and_partial_failure(self) -> None:
        """Return 1 on missing CLI flags or when any approve POST fails."""
        self.configure_fork_pr()
        self.train.head_runs = [
            self._run_record(1001, self.head, "action_required"),
            self._run_record(1002, self.head, "action_required"),
        ]
        self.train.fail_approve_ids = {1001}
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(guard, "Train", return_value=self.train),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(
                guard.main(["approve-fork-runs", "1421", "--state-dir", str(self.state)]), 1
            )
            rc = guard.main(
                [
                    "approve-fork-runs",
                    "1421",
                    "--reviewed-head",
                    self.head,
                    "--apply",
                    "--state-dir",
                    str(self.state),
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("selected=2 approved=1 failed=1", stdout.getvalue())
        self.assertEqual(len(self._approve_posts()), 2)

    def test_approve_fork_runs_gh_api_argv_and_malformed_payloads(self) -> None:
        """Verify gh api argv without --repo and fail closed on malformed workflow_runs."""
        self.configure_fork_pr()
        real_train = guard.Train(self.root, self.state)
        seen_argv: list[list[str]] = []

        def fake_execute(argv: list[str], cwd: Path) -> str:
            """Record gh api argv vectors and return minimal valid workflow_runs and jobs JSON."""
            seen_argv.append(argv)
            if "--method" in argv:
                return "{}"
            if "head_sha=" in argv[-1]:
                runs = [self._run_record(1001, self.head, "action_required")]
                return json.dumps({"total_count": 1, "workflow_runs": runs})
            if "status=in_progress" in argv[-1]:
                runs = [self._run_record(2090, "c" * 40, None)]
                return json.dumps({"total_count": 1, "workflow_runs": runs})
            if "/jobs?" in argv[-1]:
                return json.dumps({"total_count": 0, "jobs": []})
            return json.dumps({"total_count": 0, "workflow_runs": []})

        with (
            patch.object(real_train, "pr", return_value={**self.train.metadata, "number": 1421}),
            patch.object(guard, "execute", side_effect=fake_execute),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(real_train.approve_fork_runs(1421, self.head, apply=True), 0)
        runs_url = "repos/vidiko/vmafx/actions/runs"
        self.assertEqual(
            seen_argv,
            [
                ["gh", "api", f"{runs_url}?head_sha={self.head}&per_page=100"],
                ["gh", "api", f"{runs_url}?event=merge_group&status=queued&per_page=100"],
                ["gh", "api", f"{runs_url}?event=merge_group&status=in_progress&per_page=100"],
                ["gh", "api", f"{runs_url}/2090/jobs?per_page=100"],
                ["gh", "api", "--method", "POST", f"{runs_url}/1001/approve"],
            ],
        )
        bad_payloads = (
            "{}",
            '{"workflow_runs":"bad"}',
            '{"total_count":100,"workflow_runs":[]}',
            '{"workflow_runs":[{"id":"bad","head_sha":"x"}]}',
        )
        # Bounded by the four malformed JSON fixtures above.
        for bad in bad_payloads:
            with (
                self.subTest(payload=bad),
                patch.object(guard, "execute", return_value=bad),
                self.assertRaises(guard.Refused),
            ):
                real_train._workflow_runs("per_page=100")

    def test_parse_workflow_runs_rejects_malformed_run_entries(self) -> None:
        """Fail closed on non-dict runs, non-positive or bool IDs, and blank head_sha values."""
        self.configure_fork_pr()
        real_train = guard.Train(self.root, self.state)
        malformed_payloads = (
            "[]",
            '{"workflow_runs":["bad"]}',
            '{"workflow_runs":[{"head_sha":"x"}]}',
            '{"workflow_runs":[{"id":0,"head_sha":"x"}]}',
            '{"workflow_runs":[{"id":-1,"head_sha":"x"}]}',
            '{"workflow_runs":[{"id":true,"head_sha":"x"}]}',
            '{"workflow_runs":[{"id":1}]}',
            '{"workflow_runs":[{"id":1,"head_sha":""}]}',
            '{"workflow_runs":[{"id":1,"head_sha":"   "}]}',
            '{"workflow_runs":[{"id":1,"head_sha":123}]}',
        )
        # Bounded by INVENTORY_LIMIT (10 malformed JSON fixtures above).
        for bad in malformed_payloads[: guard.INVENTORY_LIMIT]:
            with (
                self.subTest(payload=bad),
                patch.object(guard, "execute", return_value=bad),
                self.assertRaises(guard.Refused),
            ):
                real_train._workflow_runs("per_page=100")
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.merge_group_runs = [
            {"id": 2001, "head_sha": "", "created_at": "2026-12-12T21:55:00Z"}
        ]
        with redirect_stdout(io.StringIO()), self.assertRaises(guard.Refused):
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertEqual(self._approve_posts(), [])

    def test_approve_fork_runs_negative_refuses_starved_job_in_progress_run(self) -> None:
        """Negative: refuse --apply and return plan rc 1 naming run and job when queued 31m."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.in_progress_merge_group_runs = [
            self._run_record(2050, "c" * 40, None, "2026-12-12T21:28:00Z")
        ]
        self.train.run_jobs[2050] = [
            self._job_record(9001, "in_progress", "2026-12-12T21:28:00Z"),
            self._job_record(9002, "queued", "2026-12-12T21:29:00Z"),
        ]
        plan_out = io.StringIO()
        with redirect_stdout(plan_out):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=False, now=now), 1)
        self.assertIn("job 9002", plan_out.getvalue())
        self.assertIn("run 2050", plan_out.getvalue())
        self.assertIn("31m 0s", plan_out.getvalue())
        with self.assertRaises(guard.Refused) as ctx:
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertIn("job 9002", str(ctx.exception))
        self.assertIn("run 2050", str(ctx.exception))
        self.assertIn("31m 0s", str(ctx.exception))
        self.assertEqual(self._approve_posts(), [])

    def test_approve_fork_runs_boundary_in_progress_job_thirty_minutes_and_page_limit(
        self,
    ) -> None:
        """Boundary: allow in-progress run job queued 30m and refuse a full page of 100 jobs."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.in_progress_merge_group_runs = [
            self._run_record(2060, "c" * 40, None, "2026-12-12T21:25:00Z")
        ]
        self.train.run_jobs[2060] = [self._job_record(9010, "queued", "2026-12-12T21:30:00Z")]
        plan_out = io.StringIO()
        with redirect_stdout(plan_out):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=False, now=now), 0)
        self.assertIn("merge_queue=ok (queued=1)", plan_out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=True, now=now), 0)
        self.assertEqual(self._approve_posts(), ["repos/vidiko/vmafx/actions/runs/1001/approve"])

        self.train.api_calls.clear()
        self.train.run_jobs[2060] = [
            self._job_record(9100 + idx, "completed", "2026-12-12T21:55:00Z")
            for idx in range(guard.INVENTORY_LIMIT)
        ]
        with self.assertRaisesRegex(guard.Refused, "incomplete"):
            self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertEqual(self._approve_posts(), [])

    def test_approve_fork_runs_positive_ignores_non_queued_jobs_in_progress_run(self) -> None:
        """Positive: approve fork runs when a 40m job in an in_progress run is in_progress."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.in_progress_merge_group_runs = [
            self._run_record(2070, "c" * 40, None, "2026-12-12T21:20:00Z")
        ]
        self.train.run_jobs[2070] = [self._job_record(9020, "in_progress", "2026-12-12T21:20:00Z")]
        plan_out = io.StringIO()
        with redirect_stdout(plan_out):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=False, now=now), 0)
        self.assertIn("merge_queue=ok (queued=0)", plan_out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.train.approve_fork_runs(1421, self.head, apply=True, now=now), 0)
        self.assertEqual(self._approve_posts(), ["repos/vidiko/vmafx/actions/runs/1001/approve"])

    def test_approve_fork_runs_negative_rejects_malformed_job_entries(self) -> None:
        """Negative: fail closed on malformed workflow job payloads, IDs, statuses, and times."""
        self.configure_fork_pr()
        real_train = guard.Train(self.root, self.state)
        malformed_payloads = (
            "[]",
            '{"jobs":"bad"}',
            '{"total_count":100,"jobs":[]}',
            '{"total_count":0,"jobs":[{"id":1,"status":"queued"}]}',
            '{"jobs":["bad"]}',
            '{"jobs":[{"status":"queued"}]}',
            '{"jobs":[{"id":0,"status":"queued"}]}',
            '{"jobs":[{"id":-1,"status":"queued"}]}',
            '{"jobs":[{"id":true,"status":"queued"}]}',
            '{"jobs":[{"id":1}]}',
            '{"jobs":[{"id":1,"status":""}]}',
            '{"jobs":[{"id":1,"status":"   "}]}',
            '{"jobs":[{"id":1,"status":123}]}',
        )
        # Bounded by INVENTORY_LIMIT (13 malformed JSON fixtures above).
        for bad in malformed_payloads[: guard.INVENTORY_LIMIT]:
            with (
                self.subTest(payload=bad),
                patch.object(guard, "execute", return_value=bad),
                self.assertRaises(guard.Refused),
            ):
                real_train._workflow_run_jobs(2080)
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [self._run_record(1001, self.head, "action_required")]
        self.train.in_progress_merge_group_runs = [
            self._run_record(2080, "c" * 40, None, "2026-12-12T21:55:00Z")
        ]
        bad_jobs: tuple[dict[str, Any], ...] = (
            {"id": 9030, "status": "", "created_at": "2026-12-12T21:55:00Z"},
            {"id": 9031, "status": "queued", "created_at": "bad-timestamp"},
        )
        # Bounded by INVENTORY_LIMIT (2 malformed job records above).
        for bad_job in bad_jobs[: guard.INVENTORY_LIMIT]:
            self.train.run_jobs[2080] = [bad_job]
            with (
                self.subTest(job=bad_job),
                redirect_stdout(io.StringIO()),
                self.assertRaises(guard.Refused),
            ):
                self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertEqual(self._approve_posts(), [])

    def test_approve_fork_runs_negative_per_run_timeout_continues_and_summarizes(self) -> None:
        """Negative: count a timed-out approve POST as failed, attempt all runs, and summarize."""
        self.configure_fork_pr()
        now = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
        self.train.head_runs = [
            self._run_record(1001, self.head, "action_required"),
            self._run_record(1002, self.head, "action_required"),
            self._run_record(1003, self.head, "action_required"),
        ]
        original_gh_api = self.train.gh_api

        def timed_out_second(endpoint: str, *, method: str = "GET") -> str:
            """Raise CommandTimedOut on run 1002 approve POST after recording the call."""
            if method == "POST" and endpoint.endswith("/1002/approve"):
                self.train.api_calls.append((method, endpoint))
                raise CommandTimedOut(("gh", "api", "--method", "POST", endpoint), 120.0, "", "")
            return original_gh_api(endpoint, method=method)

        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(self.train, "gh_api", side_effect=timed_out_second),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            rc = self.train.approve_fork_runs(1421, self.head, apply=True, now=now)
        self.assertEqual(rc, 1)
        self.assertEqual(
            self._approve_posts(),
            [
                "repos/vidiko/vmafx/actions/runs/1001/approve",
                "repos/vidiko/vmafx/actions/runs/1002/approve",
                "repos/vidiko/vmafx/actions/runs/1003/approve",
            ],
        )
        self.assertIn(
            "merge-train: run 1002 approve timed out (state unknown): "
            "command timed out after 120s: gh",
            stderr.getvalue(),
        )
        self.assertIn(
            f"PR #1421 ({self.head}): selected=3 approved=2 failed=1",
            stdout.getvalue(),
        )


if __name__ == "__main__":
    unittest.main()
