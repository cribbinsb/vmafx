#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Fixture coverage for the ticked decision-matrix record of the deliverables gate (ADR-0108).

The pull-request template places the decision matrix in the accompanying ADR's
``## Alternatives considered`` or in the research digest.  A ticked
``Decision matrix`` box therefore needs one of them in the diff: a top-level
``docs/adr/NNNN-*.md`` file that holds the heading at the head commit, or a
``docs/research/NNNN-*.md`` digest.  A table left in the PR description alone is
refused.  Every case builds a disposable repository with a base commit and a
branch, runs ``scripts/ci/deliverables-check.sh`` over it and asserts the exit
status; the local-validator cases run ``scripts/ci/validate-pr-body.sh``, which
reads the ADR at ``HEAD``.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.safe_subprocess import TextCommandResult
from scripts.lib.safe_subprocess import run as run_command

ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "scripts" / "ci" / "deliverables-check.sh"
# The validator and the gate source their neighbours by path (pr-body-input.sh,
# pr-diff-base.sh, check-toolchain-claims.sh, scripts/dev/toolchain-probe-format.sh).
VALIDATOR_DIRS = ("ci", "dev")
GIT = shutil.which("git") or "/usr/bin/git"
BASH = shutil.which("bash") or "/bin/bash"
GIT_TIMEOUT_S = 60
SCRIPT_TIMEOUT_S = 60
IDENT = {
    "GIT_AUTHOR_NAME": "Ada",
    "GIT_AUTHOR_EMAIL": "ada@example.org",
    "GIT_COMMITTER_NAME": "Ada",
    "GIT_COMMITTER_EMAIL": "ada@example.org",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

TICKED = (
    "- [ ] **Research digest** — no digest needed: trivial\n"
    "- [x] **Decision matrix** — see below\n"
    "- [ ] **AGENTS.md invariant note** — no rebase-sensitive invariants\n"
    "- [x] **Reproducer / smoke-test command** — below\n"
    "- [x] **CHANGELOG fragment** — changelog.d/fixed/x.md\n"
    "- [ ] **Rebase note** — no rebase impact: tooling only\n"
    "\n| Option | Pros | Cons |\n|---|---|---|\n| renew | small | repeats |\n"
)
RESEARCH_TICKED = TICKED.replace(
    "- [ ] **Research digest** — no digest needed: trivial\n",
    "- [x] **Research digest** — docs/research/0001-new.md\n",
)
OPTED_OUT = TICKED.replace(
    "- [x] **Decision matrix** — see below\n",
    "- [ ] **Decision matrix** — no alternatives: only-one-way fix\n",
)
ADR = "# ADR-0001: Foo\n\n## Decision\n\nRenew.\n\n## Alternatives considered\n\n| a | b |\n"
ADR_NO_MATRIX = "# ADR-0001: Foo\n\n## Decision\n\nRenew.\n"
NEEDLE = "decision matrix"


class MatrixRecordGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        self.git("init", "-q", "-b", "main")
        self.write("README.md", "base\n")
        self.write("docs/adr/0002-kept.md", ADR_NO_MATRIX.replace("0001", "0002"))
        self.write("docs/adr/0003-old.md", ADR.replace("0001", "0003"))
        self.write("docs/research/0004-old.md", "# Existing digest\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        """Run fixture Git commands for scripts/ci/deliverables-check.sh.

        Configures baseline and branch commits in the fixture repository.
        """
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            **IDENT,
        }
        done = run_command(
            [GIT, *args],
            allowed_executables=(GIT,),
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout_seconds=GIT_TIMEOUT_S,
        )
        return done.stdout

    def write(self, rel: str, content: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def branch(self, files: dict[str, str], remove: tuple[str, ...] = ()) -> None:
        for rel in remove:
            self.git("rm", "-q", rel)
        for rel, content in files.items():
            self.write(rel, content)
        self.write("changelog.d/fixed/x.md", "- fixed a thing\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def gate(self, body: str) -> TextCommandResult:
        """Run scripts/ci/deliverables-check.sh on the fixture repository.

        ADR-0108: proves a ticked decision matrix names a record in the diff.
        """
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for key in ("PR_BODY", "BASE_SHA", "HEAD_SHA"):
            env.pop(key, None)
        env.update(
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_SYSTEM="/dev/null",
            PR_BODY=body,
            BASE_SHA=self.base,
            HEAD_SHA=self.git("rev-parse", "HEAD").strip(),
        )
        return run_command(
            [BASH, str(GATE)],
            allowed_executables=(BASH,),
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )

    def validator(self, body: str) -> TextCommandResult:
        """Run the local validator, scripts/ci/validate-pr-body.sh, on the fixture branch.

        The validator hands the gate the sentinel head validator-head; its diff is
        the fixture checkout's origin/master..HEAD.  The shell scripts are copied
        in after the branch commit, so they stay out of that diff.
        """
        for sub in VALIDATOR_DIRS:
            dst = self.repo / "scripts" / sub
            dst.mkdir(parents=True, exist_ok=True)
            for src in (ROOT / "scripts" / sub).glob("*.sh"):
                shutil.copy2(src, dst / src.name)
        ci = self.repo / "scripts" / "ci"
        self.git("update-ref", "refs/remotes/origin/master", self.base)
        body_file = self.repo.parent / f"{self.repo.name}-body.md"
        body_file.write_text(body)
        self.addCleanup(body_file.unlink)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for key in ("PR_BODY", "BASE_SHA", "HEAD_SHA"):
            env.pop(key, None)
        env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        return run_command(
            [BASH, str(ci / "validate-pr-body.sh"), "--body", str(body_file)],
            allowed_executables=(BASH,),
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout_seconds=SCRIPT_TIMEOUT_S,
        )

    def assert_passes(self, res: TextCommandResult) -> None:
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def assert_refused(self, res: TextCommandResult) -> None:
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn(NEEDLE, (res.stdout + res.stderr).lower())

    # --- positive -------------------------------------------------------

    def test_new_adr_with_alternatives_considered_passes(self) -> None:
        self.branch({"scripts/ci/foo.py": "x = 1\n", "docs/adr/0001-foo.md": ADR})
        self.assert_passes(self.gate(TICKED))

    def test_edited_adr_that_now_holds_the_matrix_passes(self) -> None:
        self.branch({"docs/adr/0002-kept.md": ADR.replace("0001", "0002")})
        self.assert_passes(self.gate(TICKED))

    def test_research_digest_in_the_diff_passes(self) -> None:
        self.branch({"scripts/ci/foo.py": "x = 1\n", "docs/research/0001-foo.md": "# Digest\n"})
        self.assert_passes(self.gate(TICKED))

    def test_ticked_research_digest_passes(self) -> None:
        self.branch({"docs/research/0001-foo.md": "# Digest\n"})
        self.assert_passes(self.gate(RESEARCH_TICKED))

    def test_uncommitted_digest_is_refused_with_commit_hint(self) -> None:
        self.branch({"scripts/ci/foo.py": "x = 1\n"})
        result = self.gate(RESEARCH_TICKED)
        self.assert_refused(result)
        self.assertIn("commit the digest first", result.stdout + result.stderr)

    def test_unticked_matrix_with_the_opt_out_needs_no_record(self) -> None:
        self.branch({"scripts/ci/foo.py": "x = 1\n"})
        self.assert_passes(self.gate(OPTED_OUT))

    # --- negative -------------------------------------------------------

    def test_matrix_only_in_the_pr_body_is_refused(self) -> None:
        # Planted case: PR 3728 shape, the table sits in the description only.
        self.branch({"scripts/ci/foo.py": "x = 1\n"})
        self.assert_refused(self.gate(TICKED))

    def test_adr_without_alternatives_considered_is_refused(self) -> None:
        self.branch({"docs/adr/0001-foo.md": ADR_NO_MATRIX})
        self.assert_refused(self.gate(TICKED))

    # --- boundary -------------------------------------------------------

    def test_deleted_adr_is_not_a_record(self) -> None:
        self.branch({"scripts/ci/foo.py": "x = 1\n"}, remove=("docs/adr/0003-old.md",))
        self.assert_refused(self.gate(TICKED))

    def test_deleted_research_digest_does_not_satisfy_either_ticked_box(self) -> None:
        self.branch(
            {"scripts/ci/foo.py": "x = 1\n"},
            remove=("docs/research/0004-old.md",),
        )
        for body in (TICKED, RESEARCH_TICKED):
            with self.subTest(body=body.splitlines()[0]):
                result = self.gate(body)
                self.assert_refused(result)
                if body == RESEARCH_TICKED:
                    self.assertIn("ADR-0108 research digest", result.stdout + result.stderr)

    def test_nested_research_file_is_not_a_digest(self) -> None:
        self.branch({"docs/research/123-notes/data.txt": "not a digest\n"})
        for body in (TICKED, RESEARCH_TICKED):
            with self.subTest(body=body.splitlines()[0]):
                result = self.gate(body)
                self.assert_refused(result)
                if body == RESEARCH_TICKED:
                    self.assertIn("ADR-0108 research digest", result.stdout + result.stderr)

    def test_invalid_research_digest_shapes_are_refused(self) -> None:
        for rel in (
            "docs/research/0123-notes/data.md",
            "docs/research/123-n.md",
            "docs/research/12345-n.md",
            "docs/research/0123-n.txt",
        ):
            with self.subTest(path=rel):
                self.branch({rel: "# Digest\n"})
                for body in (TICKED, RESEARCH_TICKED):
                    result = self.gate(body)
                    self.assert_refused(result)
                    if body == RESEARCH_TICKED:
                        self.assertIn("ADR-0108 research digest", result.stdout + result.stderr)

    def test_file_under_a_directory_named_like_an_adr_is_not_a_record(self) -> None:
        self.branch({"docs/adr/0001-foo.md/inner.md": ADR})
        self.assert_refused(self.gate(TICKED))

    def test_index_fragment_is_not_a_record(self) -> None:
        self.branch({"docs/adr/_index_fragments/0001-foo.md": ADR})
        self.assert_refused(self.gate(TICKED))

    def test_capitalised_heading_counts(self) -> None:
        adr = ADR.replace("Alternatives considered", "Alternatives Considered")
        self.branch({"docs/adr/0001-foo.md": adr})
        self.assert_passes(self.gate(TICKED))

    def test_heading_must_start_its_line(self) -> None:
        self.branch({"docs/adr/0001-foo.md": ADR_NO_MATRIX + "See ## Alternatives considered\n"})
        self.assert_refused(self.gate(TICKED))

    # --- local validator -------------------------------------------------

    def test_local_validator_reads_the_adr_at_head(self) -> None:
        self.branch({"docs/adr/0001-foo.md": ADR})
        self.assert_passes(self.validator(TICKED))

    def test_local_validator_refuses_an_adr_without_the_matrix(self) -> None:
        self.branch({"docs/adr/0001-foo.md": ADR_NO_MATRIX})
        self.assert_refused(self.validator(TICKED))

    def test_local_validator_uses_head_checked_research_digest(self) -> None:
        self.branch({"docs/research/0001-foo.md": "# Digest\n"})
        self.assert_passes(self.validator(TICKED))

    def test_local_validator_accepts_ticked_research_digest(self) -> None:
        self.branch({"docs/research/0001-foo.md": "# Digest\n"})
        self.assert_passes(self.validator(RESEARCH_TICKED))


if __name__ == "__main__":
    unittest.main()
