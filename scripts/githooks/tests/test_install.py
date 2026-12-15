#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Exercise Git's real hooks with local repos and the installed framework."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

import yaml  # type: ignore[import-untyped]

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
CONFIG = """repos:
  - repo: local
    hooks:
      - id: commit-probe
        name: commit-probe
        entry: python3 probe.py pre-commit
        language: system
        stages: [pre-commit]
        always_run: true
        pass_filenames: false
      - id: message-probe
        name: message-probe
        entry: python3 probe.py commit-msg
        language: system
        stages: [commit-msg]
      - id: push-probe
        name: push-probe
        entry: python3 probe.py pre-push
        language: system
        stages: [pre-push]
        always_run: true
        pass_filenames: false
      - id: validate-pr-body
        name: validate-pr-body
        entry: scripts/git-hooks/pre-push-pr-body-lint.sh
        language: script
        stages: [pre-push]
        always_run: true
        pass_filenames: false
      - id: mkdocs-strict
        name: mkdocs-strict
        entry: scripts/git-hooks/pre-push-mkdocs-strict.sh
        language: script
        stages: [pre-push]
        files: '^(docs/|mkdocs\\.yml)'
        pass_filenames: false
"""
PROBE = """import json, os, pathlib, sys
with open(os.environ['HOOK_TEST_LOG'], 'a') as log:
    log.write(json.dumps([sys.argv[1], os.getcwd(), os.environ.get('PRE_COMMIT_LOCAL_BRANCH')]) + '\\n')
if sys.argv[1] == 'commit-msg' and pathlib.Path(sys.argv[2]).read_text().startswith('bad'):
    sys.exit(1)
if sys.argv[1] == os.environ.get('HOOK_TEST_FAIL'):
    sys.exit(1)
"""
LEFTHOOK_SHIM = '#!/bin/sh\ncall_lefthook()\n{\n  exit 0\n}\ncall_lefthook run "HOOK" "$@"\n'


class HookInstallTests(unittest.TestCase):
    def test_repository_config_and_required_ci_wiring(self) -> None:
        self.run_command("pre-commit", "validate-config", cwd=ROOT)
        config = (ROOT / ".pre-commit-config.yaml").read_text()
        self.assertIn("default_install_hook_types: [pre-commit, commit-msg, pre-push]", config)
        blocks = re.split(r"^      - id: ", config, flags=re.MULTILINE)[1:]
        push_hooks = {
            block.splitlines()[0]: block
            for block in blocks
            if re.search(r"stages: \[[^\]\n]*\bpre-push\b", block)
        }
        self.assertTrue(
            {
                "assertion-density",
                "twin-drift-check",
                "mypy-local",
                "ffmpeg-patches-apply-check",
                "validate-pr-body",
                "mkdocs-strict",
            }
            <= push_hooks.keys()
        )
        self.assertIn(
            "entry: scripts/git-hooks/pre-push-mkdocs-strict.sh", push_hooks["mkdocs-strict"]
        )
        workflow = (ROOT / ".github/workflows/lint-and-format.yml").read_text()
        precommit_job = workflow.split("  pre-commit:\n", 1)[1].split("  clang-tidy:\n", 1)[0]
        self.assertIn("# required-aggregator", precommit_job)
        # A test runs once in CI (ADR-1568): Tooling Tests runs this file; the
        # Pre-Commit job skips the hooks that only run tooling tests.
        from scripts.ci.suite_registry import suite_members  # noqa: PLC0415

        self.assertIn("scripts/githooks/tests/test_install.py", suite_members(ROOT, "tooling"))
        self.assertIn("suite_registry.py precommit-skip", precommit_job)
        lefthook = (ROOT / "lefthook.yml").read_text()
        self.assertIn("scripts/githooks/state-sync.sh", lefthook)

    def setUp(self) -> None:
        """Create an isolated temporary Git repository and remote for hook tests."""
        self.temporary = tempfile.TemporaryDirectory(prefix="vmafx-hook-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repo = self.base / "repository with spaces"
        self.repo.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "events.jsonl"
        # Isolate Git/pre-commit config and caches from the user's checkout.
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "PRE_COMMIT_"))
        }
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            PRE_COMMIT_HOME=str(self.base / "cache"),
            HOOK_TEST_LOG=str(self.log),
            PATH=f"{self.bin}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        )
        self.env.pop("SKIP", None)
        self.env.pop("VMAFX_NATIVE_HOOKS", None)
        self.env.pop("VMAFX_GIT_HOOK_ARG1", None)
        self.env.pop("LEFTHOOK", None)
        self.env.pop("LEFTHOOK_CONFIG", None)
        self.run_git("init", "-b", "master")
        self.run_git("config", "user.name", "Hook Test")
        self.run_git("config", "user.email", "hook-test@example.invalid")
        self.copy_hook_sources()
        self.write(".pre-commit-config.yaml", CONFIG)
        self.write("probe.py", PROBE)
        self.write("docs/index.md", "# Docs\n")
        self.write("mkdocs.yml", "site_name: fixture\n")
        self.write("scripts/ci/validate-pr-body.sh", "#!/bin/sh\nexit 0\n", executable=True)
        # __pycache__/ mirrors the real .gitignore (lines 13 and 23). The
        # installer imports scripts.lib.safe_subprocess, so running it inside a
        # worktree leaves scripts/lib/__pycache__/ there. Without this line the
        # fixture repo counts that as untracked and `git worktree remove` below
        # refuses with "contains modified or untracked files" -- a fixture that
        # is less faithful than the repository it stands in for, not a defect in
        # the installer.
        self.write(".gitignore", ".claude/\n.workingdir\n__pycache__/\n*.py[cod]\n")
        self.run_git("add", ".")
        self.run_git("commit", "-m", "test: fixture")
        self.remote = self.base / "remote.git"
        self.run_git("init", "--bare", str(self.remote))
        self.run_git("remote", "add", "origin", str(self.remote))
        self.write_bin(
            "gh",
            '#!/bin/sh\nif [ "${HOOK_TEST_DRAFT:-0}" = 1 ]; then\n  echo \'{"state":"OPEN","isDraft":true,"body":"draft"}\'\nelse\n  exit 1\nfi\n',
        )
        self.write_bin(
            "mkdocs",
            '#!/bin/sh\nprintf \'["mkdocs"]\\n\' >> "$HOOK_TEST_LOG"\nexit "${HOOK_TEST_MKDOCS_EXIT:-0}"\n',
        )

    def copy_hook_sources(self) -> None:
        """Copy the hook scripts, their Python helper and the engine launcher into the fixture."""
        for directory in ("githooks", "git-hooks"):
            shutil.copytree(ROOT / "scripts" / directory, self.repo / "scripts" / directory)
        helper = self.repo / "scripts/lib/safe_subprocess.py"
        helper.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "scripts/lib/safe_subprocess.py", helper)
        # state-sync.sh reaches the engine through the launcher, which runs the engine
        # the repository pins. The fixture declares no pin, so the launcher runs the
        # stand-in from PATH; it is committed so a linked worktree holds it too.
        launcher = self.repo / ".config/lefthook/engine.sh"
        launcher.parent.mkdir(parents=True)
        shutil.copy2(ROOT / ".config/lefthook/engine.sh", launcher)

    def write(self, path: str, text: str, *, executable: bool = False) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        if executable:
            target.chmod(0o755)

    def write_bin(self, name: str, text: str) -> None:
        target = self.bin / name
        target.write_text(text)
        target.chmod(0o755)

    def run_command(
        self, *args: str, cwd: Path | None = None, check: bool = True
    ) -> TextCommandResult:
        if args[0] in {"git", "bash", "pre-commit"}:
            allowed = (args[0],)
        else:
            executable = Path(args[0]).resolve(strict=True)
            executable.relative_to(self.repo)
            allowed = (str(executable),)
        result = run_command(
            args,
            allowed_executables=allowed,
            cwd=cwd or self.repo,
            env=self.env,
            text=True,
            capture_output=True,
            timeout_seconds=300,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def run_git(self, *args: str, cwd: Path | None = None, check: bool = True) -> TextCommandResult:
        return self.run_command("git", "-C", str(cwd or self.repo), *args, check=check)

    def install(self, *, cwd: Path | None = None, check: bool = True) -> TextCommandResult:
        return self.run_command("bash", "scripts/githooks/install.sh", cwd=cwd, check=check)

    def events(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_installer_worktree_removal_and_stage_failures(self) -> None:
        worktree = self.repo / ".claude/worktrees/agent-installer"
        self.run_git("worktree", "add", "-b", "installer", str(worktree))
        hooks = self.repo / ".git/hooks"
        # Match the live clone: explicit core.hooksPath and a stale source link.
        self.run_git("config", "core.hooksPath", str(hooks))
        (hooks / "pre-push").symlink_to(worktree / "scripts/git-hooks/pre-push")
        self.install(cwd=worktree)
        backups = list(hooks.glob("pre-push.vmafx-backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0].is_symlink())
        self.run_git("worktree", "remove", str(worktree))
        self.install()  # Idempotent: no extra backups and no vanished target.
        self.assertEqual(len(list(hooks.glob("pre-push.vmafx-backup-*"))), 1)
        self.run_git("switch", "-c", "feature")
        self.env["HOOK_TEST_FAIL"] = "pre-commit"
        self.assertNotEqual(
            self.run_git("commit", "--allow-empty", "-m", "test: blocked", check=False).returncode,
            0,
        )
        self.env.pop("HOOK_TEST_FAIL")
        self.assertNotEqual(
            self.run_git("commit", "--allow-empty", "-m", "bad message", check=False).returncode, 0
        )
        self.run_git("commit", "--allow-empty", "-m", "test: accepted")
        self.env["HOOK_TEST_FAIL"] = "pre-push"
        self.assertNotEqual(self.run_git("push", "origin", "feature", check=False).returncode, 0)
        self.env.pop("HOOK_TEST_FAIL")
        self.env["HOOK_TEST_MKDOCS_EXIT"] = "1"
        self.assertNotEqual(self.run_git("push", "origin", "feature", check=False).returncode, 0)
        self.env["HOOK_TEST_DRAFT"] = "1"
        self.assertNotEqual(self.run_git("push", "origin", "feature", check=False).returncode, 0)
        self.env["HOOK_TEST_MKDOCS_EXIT"] = "0"
        self.run_git("push", "origin", "feature")
        events = self.events()
        self.assertTrue(any(event[0] == "mkdocs" for event in events))
        self.assertTrue(
            any(event == ["pre-push", str(self.repo), "refs/heads/feature"] for event in events)
        )
        self.assertFalse((hooks / "pre-push").is_symlink())
        # The rebase guard must run before mutation when a sibling agent exists.
        self.run_git("worktree", "add", "-b", "sibling", str(worktree))
        result = self.run_command(str(hooks / "pre-rebase"), "master", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("agent-worktree-drift", result.stderr)
        self.run_command(str(hooks / "pre-rebase"), "master", cwd=worktree)

    def test_custom_regular_and_symlink_hooks_are_untouched(self) -> None:
        hooks = self.repo / ".git/hooks"
        path = hooks / "pre-push"
        self.write("lefthook.yml", "pre-commit:\n")
        stale = self.write_lefthook_shim("prepare-commit-msg")
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                if symlink:
                    path.symlink_to(self.base / "user-hook-not-present")
                else:
                    path.write_text("#!/bin/sh\nexit 17\n")
                before = path.readlink() if symlink else path.read_text()
                result = self.install(check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("custom hooks left untouched", result.stderr)
                self.assertEqual(path.readlink() if symlink else path.read_text(), before)
                self.assertFalse((hooks / "pre-commit").exists())
                self.assertEqual((hooks / "prepare-commit-msg").read_bytes(), stale)
                self.assertEqual(list(hooks.glob("*.vmafx-stale-*")), [])
                path.unlink()

    def write_lefthook_shim(self, hook: str) -> bytes:
        """Plant a Lefthook shim and return its original bytes."""
        path = f".git/hooks/{hook}"
        self.write(path, LEFTHOOK_SHIM.replace("HOOK", hook), executable=True)
        return (self.repo / path).read_bytes()

    def test_install_leaves_lefthook_shims_in_place_and_installs_the_rest(self) -> None:
        hooks = self.repo / ".git/hooks"
        for hook in ("pre-commit", "pre-push"):
            self.write_lefthook_shim(hook)
        result = self.install()
        self.assertIn("left lefthook's", result.stdout)
        dispatcher = (self.repo / "scripts/githooks/dispatch.sh").read_bytes()
        for hook in ("pre-commit", "pre-push"):
            with self.subTest(hook=hook):
                self.assertIn(f'call_lefthook run "{hook}"', (hooks / hook).read_text())
                self.assertEqual(list(hooks.glob(f"{hook}.vmafx-backup-*")), [])
        for hook in ("commit-msg", "pre-rebase"):
            with self.subTest(hook=hook):
                self.assertEqual((hooks / hook).read_bytes(), dispatcher)
        self.assertNotEqual(
            self.run_git("commit", "--allow-empty", "-m", "bad message", check=False).returncode, 0
        )
        self.run_git("commit", "--allow-empty", "-m", "test: accepted")

    def test_install_retires_stale_lefthook_shims(self) -> None:
        """Retire both Git-only and dispatcher stages removed from the config."""
        self.write("lefthook.yml", "rc:\nagent-checkpoint-tool:\npre-commit:\npre-push:\n")
        hooks = self.repo / ".git/hooks"
        shims = {
            hook: self.write_lefthook_shim(hook)
            for hook in ("pre-commit", "pre-push", "prepare-commit-msg", "pre-rebase")
        }

        result = self.install()

        for hook in ("pre-commit", "pre-push"):
            self.assertEqual((hooks / hook).read_bytes(), shims[hook])
            self.assertEqual(list(hooks.glob(f"{hook}.vmafx-stale-*")), [])
        self.assertFalse((hooks / "prepare-commit-msg").exists())
        self.assertEqual(
            (hooks / "pre-rebase").read_bytes(),
            (self.repo / "scripts/githooks/dispatch.sh").read_bytes(),
        )
        for hook in ("prepare-commit-msg", "pre-rebase"):
            backups = list(hooks.glob(f"{hook}.vmafx-stale-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), shims[hook])
            self.assertIn(str(backups[0]), result.stdout)
        self.assertIn("lefthook owns pre-commit, pre-push;", result.stdout)

    def test_install_keeps_lefthook_stages_from_local_config(self) -> None:
        """A stage declared only in the local config still owns its shim."""
        self.write("lefthook.yml", "pre-commit:\n")
        self.write("lefthook-local.yml", "prepare-commit-msg:\n")
        shim = self.write_lefthook_shim("prepare-commit-msg")
        hooks = self.repo / ".git/hooks"

        self.install()

        self.assertEqual((hooks / "prepare-commit-msg").read_bytes(), shim)
        self.assertEqual(list(hooks.glob("*.vmafx-stale-*")), [])

    def test_install_keeps_lefthook_shims_when_stages_are_unknown(self) -> None:
        """Incomplete or invalid config discovery must leave shims in place."""
        shim = self.write_lefthook_shim("prepare-commit-msg")
        hooks = self.repo / ".git/hooks"
        configs: tuple[dict[str, str], ...] = (
            {},
            {"lefthook.yml": "extends:\n"},
            {"lefthook.yml": "pre-commit:\n", "lefthook.json": "{}\n"},
            {".config/lefthook-local.yaml": "remotes:\n"},
            {".lefthook.yaml": "pre-commit: [\n"},
            {".lefthook-local.yml": "- pre-commit\n"},
        )
        for files in configs:
            with self.subTest(files=files):
                for path, contents in files.items():
                    self.write(path, contents)
                result = self.install()
                self.assertEqual((hooks / "prepare-commit-msg").read_bytes(), shim)
                self.assertEqual(list(hooks.glob("*.vmafx-stale-*")), [])
                self.assertEqual(result.stdout.count("lefthook stages unknown"), 1)
                self.assertRegex(
                    result.stdout,
                    r"(?m)^install-hooks: lefthook stages unknown \(.+\); "
                    r"lefthook shims left in place$",
                )
                for path in files:
                    (self.repo / path).unlink()

    def test_install_keeps_lefthook_shims_with_config_override(self) -> None:
        """Keep shims when Lefthook uses a config override."""
        self.write("lefthook.yml", "pre-commit:\n")
        self.write("other-lefthook.yml", "prepare-commit-msg:\n")
        shim = self.write_lefthook_shim("prepare-commit-msg")
        hooks = self.repo / ".git/hooks"
        self.env["LEFTHOOK_CONFIG"] = "other-lefthook.yml"
        self.addCleanup(self.env.pop, "LEFTHOOK_CONFIG", None)

        result = self.install()

        self.assertEqual(list(hooks.glob("*.vmafx-stale-*")), [])
        self.assertEqual((hooks / "prepare-commit-msg").read_bytes(), shim)
        self.assertEqual(
            [line for line in result.stdout.splitlines() if "lefthook stages unknown" in line],
            [
                "install-hooks: lefthook stages unknown (LEFTHOOK_CONFIG is set); "
                "lefthook shims left in place"
            ],
        )

    def test_install_retires_stale_lefthook_shims_with_empty_config_override(self) -> None:
        """Treat an empty override as unset and retire stale shims."""
        self.write("lefthook.yml", "pre-commit:\n")
        shim = self.write_lefthook_shim("prepare-commit-msg")
        hooks = self.repo / ".git/hooks"
        self.env["LEFTHOOK_CONFIG"] = ""
        self.addCleanup(self.env.pop, "LEFTHOOK_CONFIG", None)

        result = self.install()

        self.assertFalse((hooks / "prepare-commit-msg").exists())
        backups = list(hooks.glob("prepare-commit-msg.vmafx-stale-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), shim)
        self.assertIn(str(backups[0]), result.stdout)

    def test_install_keeps_custom_hooks_for_unconfigured_lefthook_stages(self) -> None:
        """Retirement leaves custom files and symlinked shims untouched."""
        self.write("lefthook.yml", "pre-commit:\n")
        name = "prepare-commit-msg"
        hooks = self.repo / ".git/hooks"
        path = hooks / name
        custom = "#!/bin/sh\nexit 17\n"
        self.write(f".git/hooks/{name}", custom, executable=True)

        self.install()
        self.assertEqual(path.read_text(), custom)

        shim = self.write_lefthook_shim(name)
        target = path.rename(hooks / "user-hook")
        path.symlink_to(target)

        self.install()
        self.assertEqual(path.readlink(), target)
        self.assertEqual(target.read_bytes(), shim)
        self.assertEqual(list(hooks.glob("*.vmafx-stale-*")), [])

    def test_framework_migration_preserves_legacy_and_native_stages(self) -> None:
        self.run_command(
            "pre-commit", "install", "--hook-type", "pre-commit", "--hook-type", "commit-msg"
        )
        hooks = self.repo / ".git/hooks"
        self.write(
            ".git/hooks/pre-push.legacy",
            '#!/bin/sh\nprintf \'["legacy"]\\n\' >> "$HOOK_TEST_LOG"\ncat >/dev/null\n',
            executable=True,
        )
        self.env["VMAFX_NATIVE_HOOKS"] = "1"
        self.install()
        self.assertEqual(len(list(hooks.glob("commit-msg.vmafx-backup-*"))), 1)
        self.assertNotEqual(
            self.run_git("commit", "--allow-empty", "-m", "bad native", check=False).returncode, 0
        )
        self.run_git("push", "origin", "master")
        events = self.events()
        self.assertIn(["legacy"], events)
        self.assertTrue(any(event[0] == "pre-push" for event in events))
        self.assertIn(["mkdocs"], events)

    def test_framework_hooks_commit_msg_runs_configured_stage(self) -> None:
        message = self.repo / ".git/COMMIT_EDITMSG"
        message.write_text("bad: update stuff\n", encoding="utf-8")
        rejected = self.run_command(
            "bash",
            "scripts/git-hooks/framework-hooks.sh",
            "commit-msg",
            str(message),
            check=False,
        )
        self.assertEqual(rejected.returncode, 1, rejected.stdout + rejected.stderr)
        message.write_text("fix: good\n", encoding="utf-8")
        accepted = self.run_command(
            "bash",
            "scripts/git-hooks/framework-hooks.sh",
            "commit-msg",
            str(message),
            check=False,
        )
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertTrue(any(event[0] == "commit-msg" for event in self.events()))

    def test_shipped_commit_msg_policy_rejects_nonconventional_messages(self) -> None:
        """Run the shipped conventional-pre-commit hook against positive and negative messages."""
        raw = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        repos = raw.get("repos")
        self.assertIsInstance(repos, list)
        entries = [
            repo
            for repo in repos[:200]
            if isinstance(repo, dict)
            and isinstance(repo.get("hooks"), list)
            and any(
                isinstance(hook, dict) and hook.get("id") == "conventional-pre-commit"
                for hook in repo["hooks"][:200]
            )
        ]
        self.assertEqual(len(entries), 1, "expected one conventional-pre-commit repo entry")
        config = self.repo / ".pre-commit-config.yaml"
        config.write_text(yaml.safe_dump({"repos": entries}, sort_keys=False), encoding="utf-8")
        self.run_git("add", ".pre-commit-config.yaml")
        message = self.repo / ".git/COMMIT_EDITMSG"
        # Reuse the caller's cache (PRE_COMMIT_HOME, else pre-commit's XDG/default store).
        cmd_env = {k: v for k, v in self.env.items() if k != "PRE_COMMIT_HOME"}
        if "PRE_COMMIT_HOME" in os.environ:
            cmd_env["PRE_COMMIT_HOME"] = os.environ["PRE_COMMIT_HOME"]
        cases = (
            ("negative", "update stuff\n", 1),
            ("positive", "fix: good\n", 0),
            ("boundary_fork_type", "simd: vectorise the sum\n", 0),
            ("boundary_absent_type", "bogus: x\n", 1),
        )
        for label, text, expected_rc in cases:
            with self.subTest(case=label):
                message.write_text(text, encoding="utf-8")
                result = run_command(
                    [
                        "pre-commit",
                        "run",
                        "--config",
                        str(config),
                        "--hook-stage",
                        "commit-msg",
                        "--commit-msg-filename",
                        str(message),
                        "conventional-pre-commit",
                    ],
                    allowed_executables=("pre-commit",),
                    cwd=self.repo,
                    env=cmd_env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout_seconds=300,
                )
                output = (result.stdout + result.stderr).replace("\r\n", "\n")
                self.assertEqual(result.returncode, expected_rc, output)
                expected_line = (
                    "Passed" if expected_rc == 0 else "Failed\n- hook id: conventional-pre-commit"
                )
                self.assertRegex(output, rf"(?m)^Conventional Commit\.+{expected_line}$")

    def test_missing_mkdocs_blocks_selected_docs_but_not_direct_non_docs(self) -> None:
        self.install()
        (self.bin / "mkdocs").unlink()
        # Keep the actual Git/framework toolchain, excluding every ambient
        # MkDocs installation (including a caller's activated docs virtualenv).
        for name in (
            "bash",
            "git",
            "python3",
            "pre-commit",
            "dirname",
            "mktemp",
            "rm",
            "grep",
            "cat",
        ):
            executable = shutil.which(name)
            assert executable is not None, name
            (self.bin / name).symlink_to(executable)
        self.env["PATH"] = str(self.bin)
        self.run_git("update-ref", "refs/remotes/origin/master", "HEAD")
        self.run_command("bash", "scripts/git-hooks/pre-push-mkdocs-strict.sh")
        self.run_git("update-ref", "-d", "refs/remotes/origin/master")
        result = self.run_git("push", "origin", "master", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("documentation changed but mkdocs is missing", result.stdout + result.stderr)

    def test_direct_docs_detection_consumes_large_diff_and_checks_on_git_failure(self) -> None:
        actual_git = shutil.which("git")
        assert actual_git is not None
        self.run_git("update-ref", "refs/remotes/origin/master", "HEAD")
        self.env["HOOK_TEST_REAL_GIT"] = actual_git
        self.write_bin(
            "git",
            "#!/usr/bin/env python3\n"
            "import os, signal, sys\n"
            "if sys.argv[1:3] == ['diff', '--name-only']:\n"
            "    if os.environ.get('HOOK_TEST_DIFF_FAIL') == '1':\n"
            "        sys.exit(2)\n"
            "    signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
            "    sys.stdout.write('docs/index.md\\n')\n"
            "    sys.stdout.flush()\n"
            "    for i in range(100000):\n"
            "        sys.stdout.write(f'other/path/{i}.txt\\n')\n"
            "    sys.exit(0)\n"
            "os.execv(os.environ['HOOK_TEST_REAL_GIT'], ['git', *sys.argv[1:]])\n",
        )
        for failed_diff in ("0", "1"):
            with self.subTest(failed_diff=failed_diff):
                self.env["HOOK_TEST_DIFF_FAIL"] = failed_diff
                self.log.unlink(missing_ok=True)
                self.run_command("bash", "scripts/git-hooks/pre-push-mkdocs-strict.sh")
                self.assertIn(["mkdocs"], self.events())

    def state_sync_worktree(self) -> tuple[Path, Path]:
        """Canonical ledgers, a linked worktree and the praetorctl stand-in."""
        canonical_state = self.repo / ".workingdir"
        canonical_state.mkdir()
        for name in STATE_LEDGERS:
            (canonical_state / name).write_text(f"canonical:{name}\n")
        worktree = self.base / "state worktree"
        self.run_git("worktree", "add", "-b", "state-sync-fixture", str(worktree))
        self.write_bin("praetorctl", STATE_SYNC_PRAETORCTL)
        return canonical_state, worktree

    def test_state_sync_uses_regular_worktree_mirror_and_shared_state(self) -> None:
        canonical_state, worktree = self.state_sync_worktree()
        ledger_names = STATE_LEDGERS
        local_state = worktree / ".workingdir"
        (local_state / "cache").mkdir(parents=True)
        (local_state / "cache/keep.txt").write_text("preserve me\n")

        self.run_command("bash", "scripts/githooks/state-sync.sh", cwd=worktree)

        self.assertEqual(
            (canonical_state / "STATE.md").read_text(),
            "canonical:STATE.md\nsynced:state-sync-fixture\n",
        )
        self.assertEqual((local_state / "cache/keep.txt").read_text(), "preserve me\n")
        for name in ledger_names:
            self.assertTrue((local_state / name).is_file())
            self.assertFalse((local_state / name).is_symlink())
        self.assertEqual((canonical_state / "OPEN.md").read_text(), "canonical:OPEN.md\n")

        shutil.rmtree(local_state)
        local_state.symlink_to(canonical_state, target_is_directory=True)
        result = self.run_command(
            "bash", "scripts/githooks/state-sync.sh", cwd=worktree, check=False
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be a directory, not a symlink", result.stderr)
        self.assertEqual(
            (canonical_state / "STATE.md").read_text(),
            "canonical:STATE.md\nsynced:state-sync-fixture\n",
        )

    def test_state_sync_runs_no_engine_when_the_pin_is_unusable(self) -> None:
        canonical_state, worktree = self.state_sync_worktree()
        workflow = worktree / ".github/workflows/gate.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("env:\n  PRAETOR_REF: main\n", encoding="utf-8")

        result = self.run_command(
            "bash", "scripts/githooks/state-sync.sh", cwd=worktree, check=False
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("praetor hooks: PRAETOR_REF='main'", result.stderr)
        self.assertEqual(
            (canonical_state / "STATE.md").read_text(),
            "canonical:STATE.md\n",
            "the engine on PATH ran although the pin is unusable",
        )

    def test_state_sync_takes_over_a_stale_lock_and_refuses_a_live_one(self) -> None:
        _, worktree = self.state_sync_worktree()
        lock = self.repo / ".git/vmafx-state-sync.lock"
        boot = host_boot_id()
        live, gone = os.getpid(), NO_SUCH_PID
        long_ago = time.time() - 600
        cases = [
            ("dead owner", f"pid={gone}\nboot={boot}\n", None, True),
            ("ownerless and old", None, long_ago, True),
            ("live owner", f"pid={live}\nboot={boot}\n", None, False),
            ("ownerless and fresh", None, None, False),
        ]
        if boot != "unknown":
            cases.append(("owner of an earlier boot", f"pid={live}\nboot=not-{boot}\n", None, True))
        for name, owner, mtime, stale in cases:
            with self.subTest(case=name):
                shutil.rmtree(lock, ignore_errors=True)
                lock.mkdir()
                if owner is not None:
                    (lock / "owner").write_text(owner)
                if mtime is not None:
                    os.utime(lock, (mtime, mtime))
                result = self.run_command(
                    "bash", "scripts/githooks/state-sync.sh", cwd=worktree, check=False
                )
                if stale:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("took over the stale lock", result.stderr)
                    self.assertFalse(lock.exists(), "the lock outlived the sync that took it")
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("another state synchronization owns", result.stderr)
                    self.assertEqual(
                        (lock / "owner").read_text() if owner is not None else None, owner
                    )


def host_boot_id() -> str:
    """The boot state-sync.sh records: Linux's boot_id, macOS's boot session."""
    linux = Path("/proc/sys/kernel/random/boot_id")
    if linux.is_file():
        return linux.read_text().strip()
    sysctl = shutil.which("sysctl")
    if sysctl is not None:
        result = run_command(
            (sysctl, "-n", "kern.bootsessionuuid"),
            allowed_executables=(sysctl,),
            text=True,
            capture_output=True,
            timeout_seconds=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return "unknown"


# A process id no host hands out: above every pid_max (Linux 2^22, macOS 99998).
NO_SUCH_PID = 2_147_483_000
STATE_LEDGERS = (
    "OPEN.md",
    "BACKLOG.md",
    "BUGS.md",
    "QUESTIONS.md",
    "STATE.md",
    "bugs.meta.json",
    "questions.meta.json",
)


# A stand-in for `praetorctl state sync <root>`: it requires a regular
# mirror holding every canonical ledger and its metadata, then records the
# committing branch in STATE.md.
STATE_SYNC_PRAETORCTL = (
    "#!/bin/sh\n"
    "set -eu\n"
    '[ "$1" = state ]\n'
    '[ "$2" = sync ]\n'
    "root=$3\n"
    '[ "$root" = "$PWD" ]\n'
    '[ -d "$root/.workingdir" ]\n'
    '[ ! -L "$root/.workingdir" ]\n'
    "for name in OPEN.md BACKLOG.md BUGS.md QUESTIONS.md STATE.md bugs.meta.json \\\n"
    "    questions.meta.json; do\n"
    '  grep -qx "canonical:$name" "$root/.workingdir/$name"\n'
    "done\n"
    'branch=$(git -C "$root" branch --show-current)\n'
    'printf \'synced:%s\\n\' "$branch" >> "$root/.workingdir/STATE.md"\n'
)


BRIDGE_STUB = """#!/bin/sh
printf '%s|%s|%s\\n' "$0" "$*" "$(command -v reuse || echo none)" >> "$BRIDGE_LOG"
if [ -n "${BRIDGE_ARGV_LOG:-}" ]; then
    printf '%s\\0' "$#" "$@" >> "$BRIDGE_ARGV_LOG"
fi
if [ "$1" = hook-impl ]; then cat >> "$BRIDGE_LOG"; fi
"""

# Stands in for pre-commit's commit-msg judge: a wrong or missing file fails the run.
JUDGE_STUB = """#!/bin/sh
if [ -n "${BRIDGE_ARGV_LOG:-}" ]; then
    printf '%s\\0' "$#" "$@" >> "$BRIDGE_ARGV_LOG"
fi
[ "$1" = hook-impl ] || exit 0
for last; do :; done
types='feat|fix|chore|docs|refactor|test|ci|build|perf|style|revert'
head -n 1 -- "$last" | grep -E -q "^($types)(\\([^)]+\\))?!?: .+" && exit 0
echo "stub-judge: not a conventional subject" >&2
exit 1
"""

# Runs the bridge as a child of a bash whose /proc cmdline reads
# `lefthook run ...`, for flags the real lefthook would refuse itself.
FAKE_LEFTHOOK_RUN = "bash scripts/git-hooks/framework-hooks.sh commit-msg\nexit $?\n"


def replace_lefthook_item(template: str, item: str) -> str:
    # Lefthook v2.2.2 internal/run/controller/command/replacer/replacer.go:267-294
    # (replaceQuoted): only quoted placeholders strip one enclosing apostrophe pair.
    unquoted = re.sub(r"^'(.*)'$", r"\1", item)

    def substitute(match: re.Match[str]) -> str:
        quote = match[1]
        return f"{quote}{unquoted}{quote}" if quote else item

    return re.sub(r"""(['"])\{1\}\1|\{1\}""", substitute, template)


class LefthookBridgeTests(unittest.TestCase):
    """lefthook.yml hands its framework stages to framework-hooks.sh (ADR-1249, ADR-2012)."""

    GIT_IDENTITY = (
        "-c",
        "user.name=Hook Test",
        "-c",
        "user.email=hook-test@example.invalid",
        "-c",
        "commit.gpgsign=false",
    )
    repo: Path

    def test_run_values_survive_the_windows_command_line(self) -> None:
        # lefthook on Windows starts `sh -c "<run>"` without escaping it, so a
        # double quote ends the script early; framework-hooks.sh has the detail.
        lefthook = (ROOT / "lefthook.yml").read_text(encoding="utf-8")
        runs = re.findall(r"^ +run: (.*)$", lefthook, flags=re.MULTILINE)
        self.assertGreaterEqual(len(runs), 10)
        for value in runs:
            with self.subTest(run=value):
                self.assertFalse(value.startswith(("|", ">")), "a block scalar hides its quotes")
                self.assertNotIn('"', value)
        for stage in ("pre-commit\n", "commit-msg\n", "pre-push {1} {2}\n"):
            self.assertEqual(
                lefthook.count(f"run: bash scripts/git-hooks/framework-hooks.sh {stage}"), 1
            )

    def test_lefthook_declares_commit_msg_framework_hook(self) -> None:
        config = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))
        self.assertIsInstance(config, dict)
        self.assertIn("commit-msg", config)
        commands = config["commit-msg"]["commands"]
        run_cmd = commands["framework-hooks"]["run"]
        self.assertEqual(commands["framework-hooks"].get("timeout"), "300s")
        self.assertNotIn("{1}", run_cmd)
        self.assertEqual(
            run_cmd,
            "bash scripts/git-hooks/framework-hooks.sh commit-msg",
        )

    def test_lefthook_rc_exports_hook_arg_safely(self) -> None:
        config = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))
        self.assertIsInstance(config, dict)
        rc = config.get("rc")
        self.assertEqual(rc, ".config/lefthook/hook-args.rc")
        assert isinstance(rc, str)
        self.assertRegex(rc, r"^[A-Za-z0-9._/-]+$")
        rc_path = ROOT / rc
        self.assertTrue(rc_path.is_file(), f"missing {rc_path}")
        rc_lines = [line.strip() for line in rc_path.read_text(encoding="utf-8").splitlines()]
        self.assertIn("VMAFX_GIT_HOOK_ARG1=${1-}", rc_lines)
        self.assertIn("export VMAFX_GIT_HOOK_ARG1", rc_lines)

    def copy_bridge_files(self) -> tuple[str, str]:
        rels = ("scripts/git-hooks/framework-hooks.sh", ".config/lefthook/hook-args.rc")
        for rel in rels:
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dest)
        return rels

    def prepare_message_repo(self, name: str) -> Path:
        self.repo = self.repo / name
        try:
            self.repo.mkdir()
        except OSError as error:
            self.skipTest(f"cannot create repository path {self.repo}: {error}")
        self.init_repo()
        self.copy_bridge_files()
        self.stub(".venv/bin/pre-commit")
        return self.repo / ".git"

    def run_message_job(
        self, item: str = "", env: Mapping[str, str] | None = None
    ) -> TextCommandResult:
        self.argv_log.unlink(missing_ok=True)
        config = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))
        template = config["commit-msg"]["commands"]["framework-hooks"]["run"]
        job_env = {**self.env, **env} if env else self.env
        return run_command(
            ("sh", "-c", replace_lefthook_item(template, item)),
            allowed_executables=("sh",),
            cwd=self.repo,
            env=job_env,
            input_data="",
            capture_output=True,
            text=True,
            timeout_seconds=60,
        )

    def bridge_git(
        self,
        *args: str,
        cwd: Path | None = None,
        check: bool = True,
        extra_env: Mapping[str, str] | None = None,
    ) -> TextCommandResult:
        job_env = {**self.env, **extra_env} if extra_env else self.env
        return run_command(
            (self.git, "-C", str(cwd or self.repo), *args),
            allowed_executables=(self.git,),
            cwd=cwd or self.repo,
            env=job_env,
            input_data="",
            capture_output=True,
            text=True,
            check=check,
            timeout_seconds=60,
        )

    def install_lefthook_commit_msg_shim(self) -> None:
        config = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))
        rc = config.get("rc")
        run_cmd = config["commit-msg"]["commands"]["framework-hooks"]["run"]
        self.assertNotIn("'", run_cmd)
        lines = ["#!/bin/sh"]
        if rc:
            lines.append(f"[ -f {rc} ] && . {rc}")
        lines.append(f"exec sh -c '{run_cmd}'")
        hook = self.repo / ".git/hooks/commit-msg"
        hook.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)

    def prepare_diverged_shim_branches(self, *, conflict: bool = False) -> Path:
        rels = self.copy_bridge_files()
        self.stub(".venv/bin/pre-commit")
        self.install_lefthook_commit_msg_shim()
        (self.repo / "shared.txt").write_text("base\n", encoding="utf-8")
        self.bridge_git("add", "shared.txt", *rels)
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "chore: base")
        self.bridge_git("checkout", "-b", "side")
        side_file = "shared.txt" if conflict else "side.txt"
        (self.repo / side_file).write_text("from-side\n", encoding="utf-8")
        self.bridge_git("add", side_file)
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "feat: side")
        self.bridge_git("checkout", "-")
        main_file = "shared.txt" if conflict else "main.txt"
        (self.repo / main_file).write_text("from-main\n", encoding="utf-8")
        self.bridge_git("add", main_file)
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "feat: main")
        return Path(self.bridge_git("rev-parse", "--absolute-git-dir").stdout.strip()).resolve()

    def require_lefthook(self) -> str:
        lefthook_bin = shutil.which("lefthook", path=self.env.get("PATH"))
        if lefthook_bin is None:
            if os.environ.get("VMAFX_REQUIRE_LEFTHOOK") == "1":
                self.fail("VMAFX_REQUIRE_LEFTHOOK=1 but lefthook is not on PATH")
            self.skipTest("lefthook is not on PATH; shim tests cover the rc contract")
        return lefthook_bin

    def write_minimal_lefthook_config(self) -> None:
        shipped = yaml.safe_load((ROOT / "lefthook.yml").read_text(encoding="utf-8"))
        minimal = {"rc": shipped["rc"], "commit-msg": shipped["commit-msg"]}
        (self.repo / "lefthook.yml").write_text(
            yaml.safe_dump(minimal, sort_keys=False), encoding="utf-8", newline="\n"
        )

    def prepare_direct_run(self) -> None:
        if not Path("/proc/self/cmdline").exists():
            self.skipTest("direct lefthook run needs Linux /proc")
        self.write_minimal_lefthook_config()
        self.copy_bridge_files()
        judge = self.repo / ".venv/bin/pre-commit"
        judge.parent.mkdir(parents=True, exist_ok=True)
        judge.write_text(JUDGE_STUB, encoding="utf-8", newline="\n")
        judge.chmod(0o755)

    def direct_message(self, text: str) -> Path:
        # Outside the repository, like the landing judge's mktemp file.
        holder = tempfile.TemporaryDirectory(prefix="vmafx-direct-msg-")
        self.addCleanup(holder.cleanup)
        message = Path(holder.name) / "message.txt"
        message.write_text(text, encoding="utf-8", newline="\n")
        return message

    def direct_run(self, *args: str, cwd: Path | None = None) -> TextCommandResult:
        lefthook_bin = self.require_lefthook()
        self.argv_log.unlink(missing_ok=True)
        return run_command(
            (lefthook_bin, "run", "commit-msg", "--no-tty", "--no-auto-install", *args),
            allowed_executables=(lefthook_bin,),
            cwd=cwd or self.repo,
            env=self.env,
            input_data="",
            capture_output=True,
            text=True,
            timeout_seconds=60,
        )

    def fake_lefthook_run(self, *args: str) -> TextCommandResult:
        # `exec -a` names the bash process lefthook; it runs the script file
        # called `run`, so its /proc cmdline reads `lefthook run <args>`.
        (self.repo / "run").write_text(FAKE_LEFTHOOK_RUN, encoding="utf-8", newline="\n")
        self.argv_log.unlink(missing_ok=True)
        return run_command(
            (self.bash, "-c", 'exec -a lefthook "$0" run "$@"', self.bash, *args),
            allowed_executables=(self.bash,),
            cwd=self.repo,
            env=self.env,
            input_data="",
            capture_output=True,
            text=True,
            timeout_seconds=60,
        )

    def judged_files(self) -> list[str]:
        if not self.argv_log.exists():
            return []
        return [
            word
            for call in self.argv_calls()
            if call and call[0] == "hook-impl"
            for word in call[call.index("--") + 1 :]
        ]

    def test_direct_commit_msg_run_accepts_conventional_message(self) -> None:
        self.prepare_direct_run()
        message = self.direct_message("fix: direct run\n")
        result = self.direct_run(str(message))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.judged_files(), [str(message)])

    def test_direct_commit_msg_run_refuses_bad_message(self) -> None:
        # Planted case: the judge, not the bridge, must refuse this message.
        self.prepare_direct_run()
        message = self.direct_message("not a conventional subject\n")
        result = self.direct_run(str(message))
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("stub-judge: not a conventional subject", output)
        self.assertEqual(self.judged_files(), [str(message)])

    def test_direct_commit_msg_run_resolves_relative_path_against_lefthook_cwd(self) -> None:
        self.prepare_direct_run()
        message = self.repo / "sub" / "msg.txt"
        message.parent.mkdir()
        message.write_text("fix: relative path\n", encoding="utf-8", newline="\n")
        result = self.direct_run("msg.txt", cwd=message.parent)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.judged_files(), [str(message.resolve())])

    def test_direct_commit_msg_run_value_flag_forms(self) -> None:
        self.prepare_direct_run()
        message = self.direct_message("fix: value flags\n")
        for flags in (("--command", "framework-hooks"), ("--command=framework-hooks",)):
            with self.subTest(flags=flags):
                result = self.direct_run(*flags, str(message))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.judged_files(), [str(message)])

    def test_direct_commit_msg_run_refuses_missing_extra_and_symlinked_files(self) -> None:
        self.prepare_direct_run()
        message = self.direct_message("fix: valid target\n")
        link = message.with_name("link.txt")
        link.symlink_to(message)
        cases = (
            ("none", (), "no message file in the lefthook run arguments"),
            ("two", (str(message), str(message)), "lefthook run takes one message file, got 2"),
            ("symlink", (str(link),), "is missing, a symlink or not a regular file"),
            ("missing", (str(message.with_name("absent.txt")),), "is missing, a symlink"),
        )
        for label, args, reason in cases:
            with self.subTest(case=label):
                result = self.direct_run(*args)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("framework-hooks.sh: commit-msg needs the message file", output)
                self.assertIn(reason, output)
                self.assertEqual(self.judged_files(), [])

    def test_direct_commit_msg_run_refuses_unknown_lefthook_flags(self) -> None:
        self.prepare_direct_run()
        message = self.direct_message("fix: fake lefthook\n")
        ok = self.fake_lefthook_run("commit-msg", "--job", "framework-hooks", str(message))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self.judged_files(), [str(message)])
        cases = (
            ("unknown", ("commit-msg", "--new-flag", str(message)), "outside the known set"),
            ("bool value", ("commit-msg", "--no-tty=1", str(message)), "outside the known set"),
            ("short group", ("commit-msg", "-fv", str(message)), "outside the known set"),
            ("other hook", ("pre-commit", str(message)), "not running the commit-msg hook"),
        )
        for label, args, reason in cases:
            with self.subTest(case=label):
                result = self.fake_lefthook_run(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(
                    "framework-hooks.sh: commit-msg needs the message file", result.stderr
                )
                self.assertIn(reason, result.stderr)
                self.assertEqual(self.judged_files(), [])

    def test_lefthook_install_forwards_commit_and_merge_message_files(self) -> None:
        lefthook_bin = self.require_lefthook()
        self.write_minimal_lefthook_config()
        rels = self.copy_bridge_files()
        self.stub(".venv/bin/pre-commit")
        run_command(
            (lefthook_bin, "install"),
            allowed_executables=(lefthook_bin,),
            cwd=self.repo,
            env=self.env,
            input_data="",
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=60,
        )
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self.bridge_git("add", "lefthook.yml", "base.txt", *rels)
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "chore: base")
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/COMMIT_EDITMSG"])

        self.bridge_git("checkout", "-b", "side")
        (self.repo / "side.txt").write_text("side\n", encoding="utf-8")
        self.bridge_git("add", "side.txt")
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "feat: side")
        self.bridge_git("checkout", "-")
        (self.repo / "main.txt").write_text("main\n", encoding="utf-8")
        self.bridge_git("add", "main.txt")
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "feat: main")
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(*self.GIT_IDENTITY, "merge", "--no-edit", "side")
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/MERGE_MSG"])

    def test_commit_msg_run_preserves_message_path_with_spaces(self) -> None:
        git_dir = self.prepare_message_repo("repository with spaces").resolve()
        for name in ("COMMIT_EDITMSG", "MERGE_MSG"):
            with self.subTest(name=name):
                for candidate in ("COMMIT_EDITMSG", "MERGE_MSG"):
                    (git_dir / candidate).unlink(missing_ok=True)
                message = git_dir / name
                message.touch()
                result = self.run_message_job(
                    message.as_posix(), env={"VMAFX_GIT_HOOK_ARG1": message.as_posix()}
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                install, hook = self.argv_calls()
                self.assertEqual(install, ["install-hooks"])
                self.assertEqual(hook[0], "hook-impl")
                self.assertEqual(hook[hook.index("--") + 1 :], [message.as_posix()])

    def test_commit_msg_linked_worktree_with_shell_metacharacters(self) -> None:
        rels = self.copy_bridge_files()
        self.bridge_git("add", *rels)
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "chore: init")
        self.install_lefthook_commit_msg_shim()
        marker = "vmafx_marker"
        cases = (
            ("paired", f"wt '$(touch${{IFS}}{marker};{marker})`touch${{IFS}}{marker}`'"),
            ("unmatched", f"wt it's $(touch${{IFS}}{marker}) `touch${{IFS}}{marker}`"),
        )
        for label, wt_name in cases:
            with self.subTest(case=label):
                worktree = self.repo / "worktrees" / wt_name
                self.bridge_git("worktree", "add", "-b", f"topic-{label}", str(worktree))
                self.stub(f"worktrees/{wt_name}/.venv/bin/pre-commit")
                self.argv_log.unlink(missing_ok=True)
                result = self.bridge_git(
                    *self.GIT_IDENTITY,
                    "commit",
                    "--allow-empty",
                    "-m",
                    "fix: linked worktree",
                    cwd=worktree,
                    check=False,
                )
                self.assertFalse((worktree / marker).exists(), "shell expanded worktree path")
                self.assertNotIn(marker, result.stderr)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                wt_git_dir = Path(
                    self.bridge_git("rev-parse", "--absolute-git-dir", cwd=worktree).stdout.strip()
                ).resolve()
                install, hook = self.argv_calls()
                self.assertEqual(install, ["install-hooks"])
                self.assertEqual(
                    hook[hook.index("--") + 1 :], [(wt_git_dir / "COMMIT_EDITMSG").as_posix()]
                )

    def test_commit_msg_real_git_merge_and_conflict_commit(self) -> None:
        git_dir = self.prepare_diverged_shim_branches(conflict=False)
        future = time.time_ns() + 3_600_000_000_000
        os.utime(git_dir / "COMMIT_EDITMSG", ns=(future, future))
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(*self.GIT_IDENTITY, "merge", "--no-edit", "side")
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/MERGE_MSG"])

        self.bridge_git("checkout", "side")
        (self.repo / "shared.txt").write_text("conflict-side\n", encoding="utf-8")
        self.bridge_git("add", "shared.txt")
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "feat: shared side")
        self.bridge_git("checkout", "-")
        (self.repo / "shared.txt").write_text("conflict-main\n", encoding="utf-8")
        self.bridge_git("add", "shared.txt")
        self.bridge_git(*self.GIT_IDENTITY, "commit", "-m", "feat: shared main")
        conflict = self.bridge_git(*self.GIT_IDENTITY, "merge", "--no-edit", "side", check=False)
        self.assertNotEqual(conflict.returncode, 0)
        (self.repo / "shared.txt").write_text("resolved\n", encoding="utf-8")
        self.bridge_git("add", "shared.txt")
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(*self.GIT_IDENTITY, "commit", "--no-edit")
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/COMMIT_EDITMSG"])

    def test_commit_msg_clean_merge_ignores_caller_git_reflog_action(self) -> None:
        git_dir = self.prepare_diverged_shim_branches(conflict=False)
        future = time.time_ns() + 3_600_000_000_000
        os.utime(git_dir / "COMMIT_EDITMSG", ns=(future, future))
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(
            *self.GIT_IDENTITY,
            "merge",
            "--no-edit",
            "side",
            extra_env={"GIT_REFLOG_ACTION": "external wrapper"},
        )
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/MERGE_MSG"])

    def test_commit_msg_conflict_commit_ignores_caller_git_reflog_action(self) -> None:
        self.prepare_diverged_shim_branches(conflict=True)
        conflict = self.bridge_git(*self.GIT_IDENTITY, "merge", "--no-edit", "side", check=False)
        self.assertNotEqual(conflict.returncode, 0)
        (self.repo / "shared.txt").write_text("resolved\n", encoding="utf-8")
        self.bridge_git("add", "shared.txt")
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(
            *self.GIT_IDENTITY,
            "commit",
            "--no-edit",
            extra_env={"GIT_REFLOG_ACTION": "merge wrapper"},
        )
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/COMMIT_EDITMSG"])

    def test_commit_msg_shim_overwrites_caller_hook_arg_env(self) -> None:
        rels = self.copy_bridge_files()
        self.stub(".venv/bin/pre-commit")
        self.install_lefthook_commit_msg_shim()
        stale_merge = (self.repo / ".git/MERGE_MSG").resolve()
        stale_merge.write_text("Merge branch 'stale'\n", encoding="utf-8")
        self.bridge_git("add", *rels)
        self.argv_log.unlink(missing_ok=True)
        self.bridge_git(
            *self.GIT_IDENTITY,
            "commit",
            "-m",
            "fix: plain commit",
            extra_env={"VMAFX_GIT_HOOK_ARG1": stale_merge.as_posix()},
        )
        install, hook = self.argv_calls()
        self.assertEqual(install, ["install-hooks"])
        self.assertEqual(hook[hook.index("--") + 1 :], [".git/COMMIT_EDITMSG"])

    def test_commit_msg_resolves_active_message_file(self) -> None:
        other_git_dir = self.repo / ".git"
        git_dir = self.prepare_message_repo("repository with spaces").resolve()
        self.assertIn(" ", git_dir.as_posix())
        edit_msg = git_dir / "COMMIT_EDITMSG"
        merge_msg = git_dir / "MERGE_MSG"
        edit_msg.write_text("fix: edit\n", encoding="utf-8")
        merge_msg.write_text("fix: merge\n", encoding="utf-8")

        for expected in (edit_msg, merge_msg):
            with self.subTest(valid=expected.name):
                ok = self.run_message_job(env={"VMAFX_GIT_HOOK_ARG1": expected.as_posix()})
                self.assertEqual(ok.returncode, 0, ok.stderr)
                self.assertEqual(self.argv_calls()[1][-1], expected.as_posix())

        for label, bad_env in (
            ("unset", None),
            ("empty", {"VMAFX_GIT_HOOK_ARG1": ""}),
        ):
            with self.subTest(missing=label):
                res = self.run_message_job(env=bad_env)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn("rc: in lefthook.yml", res.stderr)
                self.assertIn("lefthook install", res.stderr)
                self.assertFalse(self.argv_log.exists())

        for bad_path in (
            git_dir / "NOTES_EDITMSG",
            self.repo / "COMMIT_EDITMSG",
            other_git_dir / "COMMIT_EDITMSG",
        ):
            with self.subTest(invalid=bad_path.name, parent=bad_path.parent.name):
                bad_path.touch()
                res = self.run_message_job(env={"VMAFX_GIT_HOOK_ARG1": bad_path.as_posix()})
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn("invalid commit-msg file", res.stderr)
                self.assertIn("expected COMMIT_EDITMSG or MERGE_MSG", res.stderr)
                self.assertFalse(self.argv_log.exists())

    def test_commit_msg_rejects_unexpected_message_files(self) -> None:
        other_git_dir = self.repo / ".git"
        git_dir = self.prepare_message_repo("repository with spaces")
        for path in (
            git_dir / "unexpected-name",
            self.repo / "COMMIT_EDITMSG",
            other_git_dir / "COMMIT_EDITMSG",
        ):
            with self.subTest(path=path):
                path.touch()
                self.argv_log.unlink(missing_ok=True)
                result = self.bridge("commit-msg", path.as_posix())
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(path.as_posix(), result.stderr)
                self.assertFalse(self.argv_log.exists())

    def test_commit_msg_rejects_symlink_or_directory_message_file(self) -> None:
        git_dir = self.prepare_message_repo("repository with spaces")
        outside = self.repo.parent / "outside-commit-msg"
        outside.write_text("fix: outside\n", encoding="utf-8")
        edit_msg = git_dir / "COMMIT_EDITMSG"
        with self.subTest(kind="symlink"):
            edit_msg.unlink(missing_ok=True)
            try:
                edit_msg.symlink_to(outside)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"cannot create symlink: {error}")
            self.argv_log.unlink(missing_ok=True)
            result = self.bridge("commit-msg", edit_msg.as_posix())
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(edit_msg.as_posix(), result.stderr)
            self.assertFalse(self.argv_log.exists())
        edit_msg.unlink(missing_ok=True)

        merge_msg = git_dir / "MERGE_MSG"
        with self.subTest(kind="directory"):
            merge_msg.mkdir()
            self.argv_log.unlink(missing_ok=True)
            result = self.bridge("commit-msg", merge_msg.as_posix())
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(merge_msg.as_posix(), result.stderr)
            self.assertFalse(self.argv_log.exists())
        merge_msg.rmdir()

        self.argv_log.unlink(missing_ok=True)
        edit_msg.write_text("fix: subject\n", encoding="utf-8")
        ok = self.bridge("commit-msg", edit_msg.as_posix())
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(
            self.argv_calls(),
            [
                ["install-hooks"],
                [
                    "hook-impl",
                    "--config=.pre-commit-config.yaml",
                    "--hook-type=commit-msg",
                    "--hook-dir",
                    ".git/hooks",
                    "--",
                    edit_msg.as_posix(),
                ],
            ],
        )

    def test_commit_msg_preserves_newlines_in_directory_comparison(self) -> None:
        git_dir = self.prepare_message_repo("repository")
        other_dir = git_dir.with_name(".git\n")
        try:
            other_dir.mkdir()
        except OSError as error:
            self.skipTest(f"cannot create directory with trailing newline: {error}")
        message = other_dir / "COMMIT_EDITMSG"
        message.touch()
        self.argv_log.unlink(missing_ok=True)
        result = self.bridge("commit-msg", message.as_posix())
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn(message.as_posix().replace("\n", r"\n"), result.stderr)
        self.assertFalse(self.argv_log.exists())

    def test_commit_msg_rejects_empty_or_missing_file(self) -> None:
        git_dir = self.prepare_message_repo("repository with spaces")
        for item in ("", (git_dir / "MERGE_MSG").as_posix()):
            with self.subTest(item=item):
                self.argv_log.unlink(missing_ok=True)
                result = self.bridge("commit-msg", item)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.argv_log.exists())

    def test_agent_hook_files_are_in_the_form_lefthook_rewrites_them_to(self) -> None:
        # `lefthook uninstall` (v2.1.14 internal/command/uninstall_ai.go) re-marshals
        # both files with Go's json.MarshalIndent even when it removes nothing:
        # sorted keys, two-space indent, and <, > and & escaped. Committed in that
        # form, an uninstall leaves the checkout clean instead of dirtying both files.
        for name in (".claude/settings.json", ".codex/hooks.json"):
            with self.subTest(file=name):
                raw = (ROOT / name).read_bytes()
                parsed = json.loads(raw)
                canonical = json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                self.assertEqual(
                    raw.decode("utf-8"),
                    canonical,
                    f"rewrite {name} with json.dumps(indent=2, sort_keys=True) plus a newline",
                )
                self.assertFalse(set(canonical) & set("<>&"), "Go would escape these")

    def setUp(self) -> None:
        """Create an isolated temporary Git repository for framework-hooks.sh tests."""
        temporary = tempfile.TemporaryDirectory(prefix="vmafx-bridge-")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.log = self.repo / "bridge.log"
        self.argv_log = self.repo / "bridge.argv"
        self.bash = shutil.which("bash") or "/bin/bash"
        self.git = shutil.which("git") or "/usr/bin/git"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(
            BRIDGE_LOG=str(self.log),
            BRIDGE_ARGV_LOG=str(self.argv_log),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        self.env.pop("VMAFX_GIT_HOOK_ARG1", None)
        self.env.pop("LEFTHOOK", None)
        self.init_repo()

    def init_repo(self) -> None:
        run_command(
            (self.git, "init", "--quiet"),
            allowed_executables=(self.git,),
            cwd=self.repo,
            env=self.env,
            check=True,
            timeout_seconds=60,
        )

    def stub(self, relative: str, *, with_reuse: bool = False) -> None:
        target = self.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(BRIDGE_STUB, encoding="utf-8", newline="\n")
        target.chmod(0o755)
        if with_reuse:
            reuse = target.parent / "reuse"
            reuse.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
            reuse.chmod(0o755)

    def bridge(
        self,
        *args: str,
        path: str | None = None,
        stdin: str = "",
        env: Mapping[str, str] | None = None,
    ) -> TextCommandResult:
        """Run framework-hooks.sh in the fixture repository with optional env/PATH overrides."""
        # lefthook hands Git Bash a PWD of the C:/... form on Windows; the
        # bridge must still build a working PATH entry from it.
        cmd_env = dict(self.env, PWD=self.repo.as_posix())
        if env is not None:
            cmd_env.update(env)
        if path is not None:
            cmd_env["PATH"] = path
        return run_command(
            (self.bash, str(ROOT / "scripts/git-hooks/framework-hooks.sh"), *args),
            allowed_executables=(self.bash,),
            cwd=self.repo,
            env=cmd_env,
            input_data=stdin,
            capture_output=True,
            text=True,
            timeout_seconds=60,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    def argv_calls(self) -> list[list[str]]:
        # Each call starts with argc so even an empty argument keeps its position.
        fields = iter(self.argv_log.read_bytes().decode("utf-8").removesuffix("\0").split("\0"))
        return [[next(fields) for _ in range(int(argc))] for argc in fields]

    def test_hook_dir_follows_core_hooks_path(self) -> None:
        self.stub(".venv/bin/pre-commit")
        message = ".git/COMMIT_EDITMSG"
        (self.repo / message).touch()
        for hooks_path in ("custom-hooks", (self.repo / "absolute-hooks").as_posix()):
            with self.subTest(hooks_path=hooks_path):
                self.log.unlink(missing_ok=True)
                self.argv_log.unlink(missing_ok=True)
                run_command(
                    (self.git, "config", "--local", "core.hooksPath", hooks_path),
                    allowed_executables=(self.git,),
                    cwd=self.repo,
                    env=self.env,
                    check=True,
                    timeout_seconds=60,
                )
                for args in (("commit-msg", message), ("pre-push", "origin", "url")):
                    result = self.bridge(*args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                calls = [args for args in self.argv_calls() if args[0] == "hook-impl"]
                hook_dirs = [args[args.index("--hook-dir") + 1] for args in calls]
                self.assertEqual(hook_dirs, [hooks_path, hooks_path])

    def test_repository_virtualenv_layouts_win_and_activate_their_tools(self) -> None:
        for layout in (".venv/bin/pre-commit", ".venv/Scripts/pre-commit.exe"):
            with self.subTest(layout=layout):
                shutil.rmtree(self.repo / ".venv", ignore_errors=True)
                self.log.unlink(missing_ok=True)
                self.stub(layout, with_reuse=True)
                result = self.bridge("pre-commit")
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.calls()
                self.assertEqual(len(calls), 2, calls)
                self.assertEqual(calls[0].split("|")[1], "install-hooks")
                program, arguments, reuse = calls[1].split("|")
                self.assertTrue(program.endswith(layout), program)
                self.assertEqual(arguments, "run")
                self.assertTrue(reuse.endswith(f"{Path(layout).parent.as_posix()}/reuse"), reuse)

    def test_framework_runs_without_the_hook_repository_location(self) -> None:
        # Git exports GIT_DIR to hooks; a fixture git started under it writes into the
        # caller's repository (core.bare=true in the main checkout, 2026-11-03).
        stub = self.repo / ".venv/bin/pre-commit"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text(
            "#!/bin/sh\n"
            'printf \'%s|%s|%s|%s|%s|%s\\n\' "$1" "${GIT_DIR-unset}" "${GIT_WORK_TREE-unset}" '
            '"${GIT_INDEX_FILE-unset}" "${GIT_COMMON_DIR-unset}" '
            '"${GIT_OBJECT_DIRECTORY-unset}" >> "$BRIDGE_LOG"\n',
            encoding="utf-8",
            newline="\n",
        )
        stub.chmod(0o755)
        index = str(self.repo / ".git" / "next-index-1.lock")
        hook_env = {
            "GIT_DIR": str(self.repo / ".git"),
            "GIT_WORK_TREE": str(self.repo),
            "GIT_INDEX_FILE": index,
            "GIT_COMMON_DIR": str(self.repo / ".git"),
            "GIT_OBJECT_DIRECTORY": str(self.repo / ".git" / "objects"),
        }
        with mock.patch.dict(self.env, hook_env):
            result = self.bridge("pre-commit")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.calls(),
            [
                "install-hooks|unset|unset|unset|unset|unset",
                f"run|unset|unset|{index}|unset|unset",
            ],
        )
        script_text = (ROOT / "scripts/git-hooks/framework-hooks.sh").read_text(encoding="utf-8")
        self.assertIn(
            'env -u GIT_INDEX_FILE -u GIT_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY "$fw" install-hooks || exit 1',
            script_text,
        )

    def test_commit_msg_forwards_message_file(self) -> None:
        self.stub(".venv/bin/pre-commit")
        message = self.repo / ".git" / "COMMIT_EDITMSG"
        message.write_text("fix: subject\n", encoding="utf-8")
        result = self.bridge("commit-msg", message.as_posix())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.argv_calls(),
            [
                ["install-hooks"],
                [
                    "hook-impl",
                    "--config=.pre-commit-config.yaml",
                    "--hook-type=commit-msg",
                    "--hook-dir",
                    ".git/hooks",
                    "--",
                    message.as_posix(),
                ],
            ],
        )

    def test_commit_msg_argument_beats_inherited_stage(self) -> None:
        """Explicit stage argument overrides inherited stage; env fallback remains without args."""
        self.stub(".venv/bin/pre-commit")
        message = self.repo / ".git" / "COMMIT_EDITMSG"
        message.write_text("fix: subject\n", encoding="utf-8", newline="\n")
        expected_calls = [
            ["install-hooks"],
            [
                "hook-impl",
                "--config=.pre-commit-config.yaml",
                "--hook-type=commit-msg",
                "--hook-dir",
                ".git/hooks",
                "--",
                message.as_posix(),
            ],
        ]
        result = self.bridge("commit-msg", message.as_posix(), env={"stage": "pre-push"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.argv_calls(), expected_calls)

        # Negative control: without a positional stage, the environment fallback still
        # selects commit-msg (refusing missing VMAFX_GIT_HOOK_ARG1 and forwarding it when set).
        self.argv_log.unlink(missing_ok=True)
        missing = self.bridge(env={"stage": "commit-msg"})
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn("commit-msg needs the message file", missing.stderr)
        self.assertFalse(self.argv_log.exists())

        fallback = self.bridge(
            env={"stage": "commit-msg", "VMAFX_GIT_HOOK_ARG1": message.as_posix()}
        )
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertEqual(self.argv_calls(), expected_calls)

    def test_setup_drops_caller_lefthook_override(self) -> None:
        """Both fixture setUp methods drop LEFTHOOK so LEFTHOOK=0 cannot skip shims."""
        with mock.patch.dict(os.environ, {"LEFTHOOK": "0"}):
            self.setUp()
            install_case = HookInstallTests("test_repository_config_and_required_ci_wiring")
            self.addCleanup(install_case.doCleanups)
            install_case.setUp()
        for name, env in (
            ("LefthookBridgeTests", self.env),
            ("HookInstallTests", install_case.env),
        ):
            with self.subTest(fixture=name):
                self.assertNotIn("LEFTHOOK", env)

    def test_commit_msg_requires_message_file_argument(self) -> None:
        self.stub(".venv/bin/pre-commit")
        missing = self.bridge("commit-msg")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("framework-hooks.sh: commit-msg needs the message file", missing.stderr)
        extra = self.bridge("commit-msg", "one", "two")
        self.assertEqual(extra.returncode, 2)
        self.assertIn("framework-hooks.sh: commit-msg takes one message file", extra.stderr)

    def test_pre_push_forwards_remote_arguments_and_push_refs(self) -> None:
        self.stub(".venv/bin/pre-commit")
        refs = "refs/heads/topic 1111 refs/heads/topic 0000\n"
        url = "https://example.invalid/x.git"
        result = self.bridge("pre-push", "origin", url, stdin=refs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.argv_calls(),
            [
                ["install-hooks"],
                [
                    "hook-impl",
                    "--config=.pre-commit-config.yaml",
                    "--hook-type=pre-push",
                    "--hook-dir",
                    ".git/hooks",
                    "--",
                    "origin",
                    url,
                ],
            ],
        )
        self.assertEqual(self.calls()[2] + "\n", refs)

    def test_path_fallback_missing_framework_and_unknown_stage(self) -> None:
        tools = self.repo / "tools"
        self.stub("tools/pre-commit")
        env_cmd = shutil.which("env")
        sys_tools = self.repo / "sys_tools"
        sys_tools.mkdir(parents=True, exist_ok=True)
        if env_cmd:
            env_target = sys_tools / Path(env_cmd).name
            if not env_target.exists():
                try:
                    env_target.symlink_to(env_cmd)
                except OSError:
                    shutil.copy(env_cmd, env_target)
        path = f"{tools}{os.pathsep}{sys_tools}"
        result = self.bridge("pre-commit", path=path)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(calls[0].split("|")[1], "install-hooks")
        program, arguments = calls[1].split("|")[:2]
        self.assertTrue(program.endswith("/tools/pre-commit"), program)
        self.assertEqual(arguments, "run")
        (tools / "pre-commit").unlink()
        missing = self.bridge("pre-commit", path=path)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("pre-commit is missing", missing.stderr)
        self.stub(".venv/bin/pre-commit")
        unknown = self.bridge("post-merge")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("unknown stage", unknown.stderr)
        self.assertIn("expected pre-commit, commit-msg or pre-push", unknown.stderr)


if __name__ == "__main__":
    unittest.main()
