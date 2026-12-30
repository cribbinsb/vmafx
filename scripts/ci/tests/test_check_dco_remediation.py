#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Individual remediation commits for ``scripts/ci/check-dco.py`` (ADR-2462).

The author of an unsigned commit can add the sign-off with a later commit, so a
published pull request branch needs no history rewrite. The form is the one of
the DCO app; its third-party form is refused.
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from scripts.ci.tests import check_dco_fixture as fx  # noqa: E402
from scripts.lib.safe_subprocess import TextCommandResult, run  # noqa: E402

OTHER = ("Bob Example", "bob@example.org")
SUBJECT = "docs: add the missing sign-off"
# The quadratic form needed 42 s for a message of this size, the linear one a few ms.
MAX_READ_S = 2.0


def remediation(sha: str, ident: tuple[str, str] = fx.HUMAN) -> str:
    """The line of the DCO app for the commit ``sha``."""
    return f"I, {ident[0]} <{ident[1]}>, hereby add my Signed-off-by to this commit: {sha}"


class DcoRemediationTest(unittest.TestCase):
    """Every case is judged in pull request mode and in pre-push mode."""

    def setUp(self) -> None:
        """Create a ``feature`` branch whose first commit has no sign-off."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = fx.Repo(Path(tmp.name))
        self.repo.git(["checkout", "-q", "-b", "feature"])
        self.unsigned = self.repo.commit("fix: one", fx.HUMAN)

    def add(
        self,
        line: str,
        ident: tuple[str, str] = fx.HUMAN,
        committer: tuple[str, str] | None = None,
        *,
        signoff: bool = True,
    ) -> str:
        """Commit a message that carries ``line``."""
        return self.repo.commit(f"{SUBJECT}\n\n{line}\n", ident, signoff, committer)

    def results(self) -> list[TextCommandResult]:
        """Judge the branch as the DCO job and as the pre-push hook do."""
        modes = (
            ["--base", self.repo.base, "--head", "HEAD"],
            ["--merge-base", "main"],
        )
        return [
            run(
                [sys.executable, "-I", str(fx.GATE), *mode],
                allowed_executables=(sys.executable,),
                cwd=self.repo.path,
                env=fx.clean_env(),
                capture_output=True,
                text=True,
                check=False,
                timeout_seconds=fx.SCRIPT_TIMEOUT_S,
            )
            for mode in modes
        ]

    def assert_passes(self) -> None:
        """Both modes accept the branch and name the remediated commit."""
        for mode, done in enumerate(self.results()):
            with self.subTest(mode=mode):
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn(f"{self.unsigned[:10]} signed off by remediation", done.stdout)

    def assert_refused(self, why: str) -> None:
        """Both modes refuse the unsigned commit and say why the line does not count."""
        for mode, done in enumerate(self.results()):
            with self.subTest(mode=mode):
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(self.unsigned[:10], done.stdout)
                self.assertNotIn("signed off by remediation", done.stdout)
                self.assertIn(why, done.stdout)

    def test_positive_the_author_adds_the_signoff(self) -> None:
        """The form the DCO app documents passes."""
        self.add(remediation(self.unsigned))
        self.assert_passes()

    def test_positive_one_commit_remediates_two(self) -> None:
        """One line per commit; every named commit is covered."""
        second = self.repo.commit("fix: two", fx.HUMAN)
        self.add(f"{remediation(self.unsigned)}\n{remediation(second)}")
        self.assert_passes()

    def test_positive_case_of_name_and_address_is_ignored(self) -> None:
        """The DCO app compares name and address without case."""
        name, address = fx.HUMAN
        self.add(remediation(self.unsigned, (name.upper(), address.upper())))
        self.assert_passes()

    def test_negative_another_author_is_refused(self) -> None:
        """Nobody signs for the author in their own name."""
        self.add(remediation(self.unsigned, OTHER), OTHER)
        self.assert_refused("does not carry the name and address")

    def test_negative_the_authors_line_from_another_author_is_refused(self) -> None:
        """Copying the author's line into somebody else's commit does not count."""
        self.add(remediation(self.unsigned), OTHER)
        self.assert_refused("not made by this commit's author")

    def test_negative_third_party_form_is_refused(self) -> None:
        """The app's "On behalf of" form does not count, whoever commits it."""
        behalf = f"On behalf of {fx.HUMAN[0]} <{fx.HUMAN[1]}>, "
        for ident in (OTHER, fx.HUMAN):
            with self.subTest(ident=ident):
                self.add(behalf + remediation(self.unsigned, ident), ident)
                self.assert_refused("on behalf of somebody else is not accepted")

    def test_boundary_only_the_full_id_counts(self) -> None:
        """An id one digit short is refused and named."""
        self.add(remediation(self.unsigned[:-1]))
        self.assert_refused(f"it names {self.unsigned[:-1]}, not the full commit id")

    def test_negative_a_commit_that_is_not_named_stays_refused(self) -> None:
        """A remediation commit covers only the commits it names."""
        second = self.repo.commit("fix: two", fx.HUMAN)
        self.add(remediation(second))
        for mode, done in enumerate(self.results()):
            with self.subTest(mode=mode):
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(f"{second[:10]} signed off by remediation", done.stdout)
                self.assertNotIn(f"{self.unsigned[:10]} signed off by", done.stdout)

    def test_negative_the_remediation_commit_needs_a_signoff(self) -> None:
        """The line alone is no sign-off."""
        self.add(remediation(self.unsigned), signoff=False)
        self.assert_refused("no sign-off with its author's own address")

    def test_negative_the_committers_signoff_does_not_count(self) -> None:
        """A sign-off of the committer is not one of the author."""
        self.add(remediation(self.unsigned), committer=OTHER)
        self.assert_refused("no sign-off with its author's own address")

    def test_negative_a_quoted_line_does_not_count(self) -> None:
        """The line starts at the first column, as in the DCO app."""
        self.add(f"> {remediation(self.unsigned)}")
        self.assert_refused("no 'Signed-off-by:")

    def test_negative_attribution_is_not_remediated(self) -> None:
        """The line adds a sign-off; it does not lift the attribution refusal."""
        bad = self.repo.commit(
            "fix: two\n\nCo-authored-by: Claude <noreply@anthropic.com>\n", fx.HUMAN
        )
        self.add(f"{remediation(self.unsigned)}\n{remediation(bad)}")
        for mode, done in enumerate(self.results()):
            with self.subTest(mode=mode):
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertNotIn(f"{bad[:10]} signed off by remediation", done.stdout)

    def test_negative_same_address_with_another_author_name_is_refused(self) -> None:
        """The author of the remediation commit is compared by name and address."""
        self.add(remediation(self.unsigned), ("Someone Else", fx.HUMAN[1]))
        self.assert_refused("not made by this commit's author")

    def test_the_printed_line_can_be_copied_as_it_is(self) -> None:
        """The advice prints the line at the first column, where the check reads it."""
        line = remediation(self.unsigned)
        for mode, done in enumerate(self.results()):
            with self.subTest(mode=mode):
                self.assertIn(line, done.stdout.splitlines())
        self.add(line)
        self.assert_passes()

    def test_boundary_a_hostile_message_is_read_in_linear_time(self) -> None:
        """Near misses that fill a message must not make the check scan it again and again."""
        gate = fx.load_gate("dco_remediation_gate")
        for hostile in ("On behalf of " + ", I, " * 40_000, "I, " * 60_000, "I, a <" * 30_000):
            with self.subTest(start=hostile[:16]):
                commit = gate.Commit("0" * 40, "", "", "", "", "", hostile)
                start = time.process_time()
                self.assertEqual(gate.remediation_lines([commit]), [])
                self.assertLess(time.process_time() - start, MAX_READ_S)


if __name__ == "__main__":
    unittest.main()
