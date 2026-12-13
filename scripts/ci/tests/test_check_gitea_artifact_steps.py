# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Positive, negative and boundary cases for check_gitea_artifact_steps.py (HISS-15)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs in the hook env

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/ci/check_gitea_artifact_steps.py"
V7 = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9  # v7.0.2"
V3 = "actions/upload-artifact@c6a366c94c3e0affe28c06c8df20a878f24da3cf  # v3.2.2"
DL8 = "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333  # v8.0.2"
DL3 = "actions/download-artifact@a9bc5e6ef2cb54c177f32aa5726adaa15e7e2d59  # v3.1.0"

GOOD = f"""\
name: Good
on: push
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - name: Upload log
        if: ${{{{ (always()) && env.GITEA_ACTIONS != 'true' }}}}
        uses: {V7}
        with:
          name: log
          path: build/log.txt
      - name: Upload log (Gitea)
        if: ${{{{ (always()) && env.GITEA_ACTIONS == 'true' }}}}
        uses: {V3}
        with:
          name: log
          path: build/log.txt
"""

UNGUARDED = f"""\
name: Unguarded
on: push
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - name: Upload log
        if: always()
        uses: {V7}
        with:
          name: log
          path: build/log.txt
      - uses: {V7}
        with:
          name: other
          path: out
"""

PATTERN_DOWNLOAD = f"""\
name: Pattern
on: push
jobs:
  merge:
    runs-on: ubuntu-24.04
    steps:
      - name: Download digests
        uses: {DL8}
        with:
          pattern: digest-*
          merge-multiple: true
"""


class GiteaArtifactCheckTests(unittest.TestCase):
    """Run the checker against throw-away workflow files."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "wf.yml"

    def run_check(self, text: str, *extra: str) -> subprocess.CompletedProcess[str]:
        self.path.write_text(textwrap.dedent(text), encoding="utf-8")
        return subprocess.run(  # noqa: S603 -- fixed interpreter and script argv
            [sys.executable, str(SCRIPT), *extra, str(self.path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def test_guarded_step_with_v3_twin_passes(self) -> None:
        result = self.run_check(GOOD)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unguarded_step_fails(self) -> None:
        result = self.run_check(UNGUARDED)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not guarded", result.stdout)
        self.assertEqual(result.stdout.count("not guarded"), 2)

    def test_twin_with_other_inputs_fails(self) -> None:
        head, _, tail = GOOD.rpartition("path: build/log.txt")
        result = self.run_check(head + "path: other" + tail)
        self.assertEqual(result.returncode, 1)
        self.assertIn("other with: inputs", result.stdout)

    def test_missing_twin_fails(self) -> None:
        text = GOOD.split("      - name: Upload log (Gitea)", maxsplit=1)[0]
        result = self.run_check(text)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no Gitea twin", result.stdout)

    def test_twin_with_other_condition_fails(self) -> None:
        result = self.run_check(
            GOOD.replace("(always()) && env.GITEA_ACTIONS ==", "env.GITEA_ACTIONS ==")
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("not its Gitea twin", result.stdout)

    def test_stray_v3_pin_fails(self) -> None:
        text = GOOD + f"      - uses: {V3}\n        with:\n          name: x\n          path: y\n"
        result = self.run_check(text)
        self.assertEqual(result.returncode, 1)
        self.assertIn("v3 pin outside a Gitea twin", result.stdout)

    def test_skip_without_marker_fails(self) -> None:
        text = (
            PATTERN_DOWNLOAD.replace(
                "        uses:", "        if: ${{ env.GITEA_ACTIONS != 'true' }}\n        uses:"
            )
            + "      - if: ${{ env.GITEA_ACTIONS == 'true' }}\n        run: true\n"
        )
        result = self.run_check(text)
        self.assertEqual(result.returncode, 1)
        self.assertIn("neither the v3 pin nor a named skip", result.stdout)

    def test_skip_where_v3_would_do_fails(self) -> None:
        text = (
            GOOD.split("        uses: " + V3, maxsplit=1)[0]
            + "        run: echo 'skipped on Gitea'\n"
        )
        result = self.run_check(text)
        self.assertEqual(result.returncode, 1)

    def test_write_fixes_plain_and_conditioned_steps(self) -> None:
        result = self.run_check(UNGUARDED, "--write")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        steps = yaml.safe_load(self.path.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[0]["if"], "${{ (always()) && env.GITEA_ACTIONS != 'true' }}")
        self.assertEqual(steps[1]["uses"], V3.split(maxsplit=1)[0])
        self.assertEqual(steps[1]["with"], steps[0]["with"])
        self.assertEqual(steps[2]["if"], "${{ env.GITEA_ACTIONS != 'true' }}")
        self.assertEqual(steps[3]["name"], "Upload artifact (Gitea)")

    def test_write_names_the_skip_for_pattern_download(self) -> None:
        result = self.run_check(PATTERN_DOWNLOAD, "--write")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        steps = yaml.safe_load(self.path.read_text(encoding="utf-8"))["jobs"]["merge"]["steps"]
        self.assertIn("skipped on Gitea", steps[1]["run"])
        self.assertIn("merge-multiple, pattern", steps[1]["run"])
        self.assertNotIn("uses", steps[1])

    def test_write_is_idempotent(self) -> None:
        self.run_check(UNGUARDED, "--write")
        first = self.path.read_text(encoding="utf-8")
        result = subprocess.run(  # noqa: S603 -- fixed interpreter and script argv
            [sys.executable, str(SCRIPT), "--write", str(self.path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.path.read_text(encoding="utf-8"), first)

    def test_file_without_artifact_steps_passes(self) -> None:
        result = self.run_check("name: Empty\non: push\njobs: {}\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_download_from_job_output_passes(self) -> None:
        """Downloading an artifact named via needs.<job>.outputs passes."""
        result = self.run_check(f"""\
            name: DownloadOutput
            on: push
            jobs:
              gate:
                needs: analysis
                runs-on: ubuntu-26.04
                steps:
                  - name: Download report
                    if: ${{{{ env.GITEA_ACTIONS != 'true' }}}}
                    uses: {DL8}
                    with:
                      name: ${{{{ needs.analysis.outputs.artifact }}}}
                      path: out
                  - name: Download report (Gitea)
                    if: ${{{{ env.GITEA_ACTIONS == 'true' }}}}
                    uses: {DL3}
                    with:
                      name: ${{{{ needs.analysis.outputs.artifact }}}}
                      path: out
            """)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 file(s): every artifact step has a Gitea path", result.stdout)
        self.assertNotIn("run_attempt", result.stdout + result.stderr)

    def test_download_name_with_run_attempt_fails(self) -> None:
        """Downloading by a name containing github.run_attempt fails and --write keeps it."""
        text = f"""\
            name: DownloadAttempt
            on: push
            jobs:
              gate:
                runs-on: ubuntu-26.04
                steps:
                  - name: Fetch scorecard
                    if: ${{{{ env.GITEA_ACTIONS != 'true' }}}}
                    uses: {DL8}
                    with:
                      name: scorecard-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}
                      path: out
                      digest-mismatch: error
                  - name: Fetch scorecard (Gitea)
                    if: ${{{{ env.GITEA_ACTIONS == 'true' }}}}
                    shell: bash
                    run: echo '::warning::artifact download skipped on Gitea'
        """
        result = self.run_check(text)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{self.path} job gate step 1 (Fetch scorecard)", result.stdout)
        self.assertIn("with.name uses github.run_attempt", result.stdout)
        self.assertIn(
            "re-run of failed jobs keeps the uploading job's earlier attempt", result.stdout
        )
        self.assertIn("needs.<job>.outputs", result.stdout)
        before = self.path.read_text(encoding="utf-8")
        write_result = self.run_check(text, "--write")
        self.assertEqual(write_result.returncode, 1)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_download_pattern_with_run_attempt_fails(self) -> None:
        """Downloading by a pattern containing github.run_attempt is refused."""
        result = self.run_check(f"""\
            name: DownloadPatternAttempt
            on: push
            jobs:
              merge:
                runs-on: ubuntu-26.04
                steps:
                  - name: Download digests
                    if: ${{{{ env.GITEA_ACTIONS != 'true' }}}}
                    uses: {DL8}
                    with:
                      pattern: digest-${{{{ github.run_attempt }}}}-*
                      merge-multiple: true
                  - name: Download digests (Gitea)
                    if: ${{{{ env.GITEA_ACTIONS == 'true' }}}}
                    shell: bash
                    run: echo '::warning::artifact download skipped on Gitea'
            """)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{self.path} job merge step 1 (Download digests)", result.stdout)
        self.assertIn("with.pattern uses github.run_attempt", result.stdout)
        self.assertIn(
            "re-run of failed jobs keeps the uploading job's earlier attempt", result.stdout
        )
        self.assertIn("needs.<job>.outputs", result.stdout)

    def test_upload_name_with_run_attempt_passes(self) -> None:
        """Uploading an artifact whose name includes github.run_attempt remains allowed."""
        result = self.run_check(
            GOOD.replace("name: log", "name: log-${{ github.run_id }}-${{ github.run_attempt }}")
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 file(s): every artifact step has a Gitea path", result.stdout)
        self.assertNotIn("run_attempt", result.stdout + result.stderr)

    def test_download_v3_twin_with_run_attempt_reported_once(self) -> None:
        """A paired Gitea v3 download twin is not reported a second time."""
        result = self.run_check(f"""\
            name: PairedDownloadAttempt
            on: push
            jobs:
              gate:
                runs-on: ubuntu-26.04
                steps:
                  - name: Download log
                    if: ${{{{ env.GITEA_ACTIONS != 'true' }}}}
                    uses: {DL8}
                    with:
                      name: log-${{{{ github.run_attempt }}}}
                      path: out
                  - name: Download log (Gitea)
                    if: ${{{{ env.GITEA_ACTIONS == 'true' }}}}
                    uses: {DL3}
                    with:
                      name: log-${{{{ github.run_attempt }}}}
                      path: out
            """)
        self.assertEqual(result.returncode, 1)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertIn("step 1 (Download log)", lines[0])

    def test_repository_workflows_pass(self) -> None:
        result = subprocess.run(  # noqa: S603 -- fixed interpreter and script argv
            [sys.executable, str(SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
