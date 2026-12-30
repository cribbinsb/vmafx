# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check ONNX source restrictions and the ClangBuildAnalyzer guard."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]  # PyYAML ships no stubs in the hook env

from scripts.ci import check_ort_tarball_pins as guard

ROOT = Path(__file__).resolve().parents[3]
SHAPE_FINDING = "container ort_nuget_install.py instruction violates canonical RUN shape (allowed beside the helper: an ORT_VERSION assignment and ldconfig; put other commands in their own RUN)"
ORT_CI_STEP_NAME = "ONNX Runtime C tarballs have verified sha256 pins (ADR-3334)"
ORT_GUARD_RUN = '"$RUNNER_TEMP/dist/bin/python" -B scripts/ci/check_ort_tarball_pins.py'


def _maintainer_request_item(adr_text: str) -> str | None:
    """Extract the paraphrased maintainer-request list item from `## References`."""
    references = re.split(r"(?m)^#", adr_text.partition("## References\n")[2], maxsplit=1)[0]
    match = re.search(
        r"(?m)^- (?:req|Q\d+\.\d+) \(paraphrased[^\n]*(?:\n +(?![-\s])[^\n]*)*",
        references,
    )
    return match.group(0) if match is not None else None


def _runs_ort_guard(run_cmd: str) -> bool:
    """True when a `run` line, after leading whitespace, starts with the hashed-venv guard call."""
    lines = run_cmd.splitlines()[: guard.MAX_RUN_LINES]
    return any(line.lstrip().startswith(ORT_GUARD_RUN) for line in lines)


def _literal_run(one_line_run: str) -> str:
    """Move a `- run: <command>` fixture into a `run: |` block so Bash, not YAML, reads `#`."""
    return one_line_run.replace("- run: ", "- run: |\n    ", 1)


def _shell_workflow(top: str, job: str, step_shell: str) -> str:
    """Return a one-job ORT workflow under `top` and `job` default blocks, with an optional step shell."""
    call = 'python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" --prefix /opt/ort'
    shell_line = f"        shell: {step_shell}\n" if step_shell else ""
    return (
        f"{top}jobs:\n  build:\n{job}    steps:\n      - name: Install ORT\n{shell_line}"
        f'        env:\n          ORT_VERSION: "1.29.0"\n        run: |\n          {call}\n'
    )


def _ort_ci_venv_problems(workflow_text: str, lock_text: str) -> list[str]:
    """Verify release-script-contract runs the ORT pin guard in an unconditional hashed venv."""
    problems: list[str] = []
    if re.search(r"(?im)^pyyaml==[0-9.]+\b", lock_text) is None:
        problems.append("requirements/locks/build.txt does not pin pyyaml")
    doc = yaml.safe_load(workflow_text)
    steps = doc["jobs"]["release-script-contract"]["steps"]
    venv_idx: int | None = None
    ort_idx: int | None = None
    for idx, step in enumerate(steps[: guard.MAX_YAML_NODES]):
        run_cmd = str(step.get("run", ""))
        if (
            venv_idx is None
            and '"$RUNNER_TEMP/dist"' in run_cmd
            and "--require-hashes" in run_cmd
            and "requirements/locks/build.txt" in run_cmd
        ):
            venv_idx = idx
            if "if" in step:
                problems.append("hashed venv step must not be conditional")
        if step.get("name") == ORT_CI_STEP_NAME:
            ort_idx = idx
            if "if" in step:
                problems.append("ORT pin step must not be conditional")
            if not _runs_ort_guard(run_cmd):
                problems.append("ORT pin step must run in $RUNNER_TEMP/dist")
    if venv_idx is None or ort_idx is None or venv_idx > ort_idx:
        problems.append("hashed venv must be built before or in the ORT pin step")
    return problems


class TestOrtDocumentation(unittest.TestCase):
    adr = ROOT / "docs/adr/3561-ort-nuget.md"
    notes = ROOT / "docs/development/ci-workflow-notes/tests-and-quality-gates.md"

    def test_index_tags_match_decision(self) -> None:
        header = self.adr.read_text(encoding="utf-8").partition("- **Tags**: ")[2].splitlines()[0]
        fragment = self.adr.parent / "_index_fragments" / self.adr.name
        tags = fragment.read_text(encoding="utf-8").strip().strip("|").rsplit("|", 1)[1]
        self.assertEqual(set(tags.strip().split(", ")), set(header.replace("`", "").split(", ")))

    def test_decision_cites_maintainer_request(self) -> None:
        """Require the paraphrased maintainer-request bullet itself to cite NuGet."""
        item = _maintainer_request_item(self.adr.read_text(encoding="utf-8"))
        if item is None:
            self.fail("missing paraphrased maintainer request in ## References")
        self.assertIn("NuGet", item)
        other_bullet = (
            "## References\n\n"
            "- req (paraphrased, 2026-11-18, source): shared helper\n"
            "  with pinned version.\n"
            "- Other reference mentioning NuGet.\n"
        )
        detached_para = (
            "## References\n\n"
            "- req (paraphrased, 2026-11-18, source): shared helper.\n\n"
            "  NuGet in a detached paragraph.\n"
        )
        for doc in (other_bullet, detached_para)[: guard.MAX_COMMAND_LINES]:
            extracted = _maintainer_request_item(doc)
            self.assertEqual(extracted is not None and "NuGet" in extracted, False)

    def test_rule_enforcement_runs_ort_guard_in_hashed_venv(self) -> None:
        """Require rule-enforcement.yml to run check_ort_tarball_pins.py in the hashed venv."""
        workflow_text = (ROOT / ".github/workflows/rule-enforcement.yml").read_text(
            encoding="utf-8"
        )
        lock_text = (ROOT / "requirements/locks/build.txt").read_text(encoding="utf-8")
        self.assertEqual(_ort_ci_venv_problems(workflow_text, lock_text), [])
        reverted = workflow_text.replace(
            '"$RUNNER_TEMP/dist/bin/python" -B scripts/ci/check_ort_tarball_pins.py',
            "python3 scripts/ci/check_ort_tarball_pins.py",
        )
        self.assertEqual(
            _ort_ci_venv_problems(reverted, lock_text),
            ["ORT pin step must run in $RUNNER_TEMP/dist"],
        )
        commented = workflow_text.replace(
            f"          {ORT_GUARD_RUN}\n", f"          # {ORT_GUARD_RUN}\n"
        )
        self.assertEqual(workflow_text.count(f"          {ORT_GUARD_RUN}\n"), 1)
        self.assertEqual(
            _ort_ci_venv_problems(commented, lock_text),
            ["ORT pin step must run in $RUNNER_TEMP/dist"],
        )

    def coverage_notes(self) -> str:
        text = self.notes.read_text(encoding="utf-8").partition("## coverage\n")[2]
        return " ".join(text.partition("\n## ")[0].split())

    def test_coverage_documents_driverless_provider_limit(self) -> None:
        self.assertRegex(self.coverage_notes(), r"does not assert that the CUDA provider attaches")

    def test_coverage_documents_cache_repair_scope(self) -> None:
        notes = self.coverage_notes()
        self.assertIn("repairs the current run only", notes)
        self.assertIn("gh cache delete", notes)
        self.assertIn("pin catalog rotates the key", notes)


class TestOrtGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_local_unittest_discovery_includes_all_guard_cases(self) -> None:
        source = Path(__file__).read_text(encoding="utf-8")
        expected = len(re.findall(r"^(?:    )?def test_\w+\(", source, re.MULTILINE))
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
        self.assertGreater(expected, 0)
        self.assertEqual(suite.countTestCases(), expected)

    def test_old_source_and_direct_nuget_refused(self) -> None:
        tmp_path = Path(self.temp.name)
        workflow = tmp_path / "test.yml"
        for source, message in (
            ("https://github.com/microsoft/onnxruntime/releases/download/v1/file", "old ONNX"),
            (
                "https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/file",
                "must use helper",
            ),
        ):
            workflow.write_text(f"run: curl {source}\n", encoding="utf-8")
            rc, findings = guard.check_tarball_pins(files=[workflow])
            assert rc == 1
            assert message in "\n".join(findings)

    def test_bad_pin_refused(self) -> None:
        tmp_path = Path(self.temp.name)
        pins = tmp_path / "scripts/ci/ort-nuget-pins.json"
        pins.parent.mkdir(parents=True)
        for bad_entry, message in (
            ({"sha256": "a" * 63, "size": 10}, "malformed sha256"),
            ({"sha256": "a" * 64, "size": 0}, "invalid size"),
            ({"sha256": "a" * 64, "size": -5}, "invalid size"),
        ):
            pins.write_text(
                json.dumps({"packages": {"cpu": {"versions": {"1.0": bad_entry}}}}),
                encoding="utf-8",
            )
            rc, findings = guard.check_tarball_pins(root=tmp_path)
            assert rc == 1
            assert message in "\n".join(findings)

    def test_workflow_helper_version_pin_positive_and_negative(self) -> None:
        tmp_path = Path(self.temp.name)
        workflow = tmp_path / "workflow.yml"
        workflow.write_text(
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - name: Install CPU ORT\n"
            "        env:\n"
            '          ORT_VERSION: "1.29.0"\n'
            "        run: |\n"
            '          python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" \\\n'
            "            --prefix /opt/onnxruntime\n"
            "      - name: Install GPU ORT\n"
            "        env:\n"
            '          ORT_VERSION: "1.22.0"\n'
            "        run: |\n"
            '          python3 scripts/ci/ort_nuget_install.py --package gpu --version "${ORT_VERSION}" \\\n'
            "            --prefix /opt/onnxruntime\n",
            encoding="utf-8",
        )
        rc, findings = guard.check_tarball_pins(files=[workflow])
        assert rc == 0, findings

        for pkg_arg, unpinned_ver, pkg_label in (
            ("", "1.99.0", "cpu"),
            ("--package gpu ", "1.29.0", "gpu"),
        ):
            workflow.write_text(
                "jobs:\n"
                "  build:\n"
                "    steps:\n"
                "      - name: Install ORT\n"
                "        env:\n"
                f'          ORT_VERSION: "{unpinned_ver}"\n'
                "        run: |\n"
                f'          python3 scripts/ci/ort_nuget_install.py {pkg_arg}--version "${{ORT_VERSION}}" \\\n'
                "            --prefix /opt/onnxruntime\n",
                encoding="utf-8",
            )
            rc, findings = guard.check_tarball_pins(files=[workflow])
            assert rc == 1
            assert f"unpinned ORT_VERSION '{unpinned_ver}' for package '{pkg_label}'" in "\n".join(
                findings
            )

    def test_multiple_helper_commands_use_their_own_arguments(self) -> None:
        workflow = Path(self.temp.name) / "commands.yml"
        packages: dict[str, dict[str, Any]] = {
            "cpu": {"versions": {"1.0": {}}},
            "gpu": {"versions": {"2.0": {}}},
        }
        first = "    python ort_nuget_install.py --package cpu --version 1.0\n"
        second = "    python ort_nuget_install.py --package gpu --version 2.0\n"
        workflow.write_text("- run: |\n" + first + second)
        self.assertEqual(guard.scan_file(workflow, packages)[0], [])
        workflow.write_text("- run: |\n" + first + second.replace("2.0", "1.0"))
        findings = guard.scan_file(workflow, packages)[0]
        self.assertEqual(len(findings), 1)
        self.assertIn(":3: unpinned ORT_VERSION '1.0' for package 'gpu'", findings[0])

    def test_cpu_and_gpu_calls_share_a_shell_line(self) -> None:
        workflow = Path(self.temp.name) / "commands.yml"
        packages: dict[str, dict[str, Any]] = {
            "cpu": {"versions": {"1.0": {}}},
            "gpu": {"versions": {"2.0": {}}},
        }
        cpu = 'python3 ort_nuget_install.py --prefix "a;b" --version 1.0'
        gpu = 'python3 ort_nuget_install.py --package "gpu" --version '
        for separator in ("; ", " && ", " || ", " | ", " && " + chr(92) + "\n    "):
            with self.subTest(separator=separator):
                command = "- run: |\n    " + cpu + separator + gpu
                workflow.write_text(command + "2.0\n", encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], [])
                workflow.write_text(command + "9.9\n", encoding="utf-8")
                self.assertEqual(
                    guard.scan_file(workflow, packages)[0],
                    [f"{workflow}:2: unpinned ORT_VERSION '9.9' for package 'gpu'"],
                )

    def test_helper_version_bindings(self) -> None:
        workflow = Path(self.temp.name) / "bindings.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        prefix = '- name: install\n  env:\n    ORT_VERSION: "1.0"\n  run: |\n'
        call = '    python ort_nuget_install.py --version "$ORT_VERSION"\n'
        for assignment, expected in (
            ("", False),
            ("    ORT_VERSION=1.0\n", True),
            ("    ORT_VERSION=9.0\n", True),
            ('    ORT_VERSION="$NEXT_VERSION"\n', True),
            ('    ORT_VERSION="$(cat version)"\n', True),
            ('    ORT_VERSION="${NEXT_VERSION:-1.0}"\n', True),
            ("    # ORT_VERSION=9.0\n", False),
        ):
            with self.subTest(assignment=assignment):
                workflow.write_text(prefix + assignment + call)
                findings = guard.scan_file(workflow, packages)[0]
                self.assertEqual(bool(findings), expected, findings)
                if expected:
                    self.assertIn(":6: ambiguous ORT_VERSION in step", findings[0])

    def test_inline_nonliteral_helper_version(self) -> None:
        workflow = Path(self.temp.name) / "inline.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        tail = 'python3 ort_nuget_install.py --version "$ORT_VERSION"\n'
        cases = (
            (
                f'- run: |\n    ORT_VERSION=1.0 && ORT_VERSION="$NEXT_VERSION" && {tail}',
                ":2: ambiguous ORT_VERSION in step",
            ),
            (
                '- name: install\n  env:\n    ORT_VERSION: "1.0"\n  run: |\n'
                f'    true && ORT_VERSION="$NEXT_VERSION" && {tail}',
                ":5: ambiguous ORT_VERSION in step",
            ),
            (
                f'- run: |\n    ORT_VERSION="1.0$NEXT_VERSION" {tail}',
                ":2: ambiguous ORT_VERSION in step",
            ),
            (
                f"- run: |\n    ORT_VERSION=1.0#$NEXT_VERSION {tail}",
                ":2: ambiguous ORT_VERSION in step",
            ),
            (
                f"- run: |\n    ORT_VERSION=1.0$(echo ORT_VERSION=1.0 ) {tail}",
                ":2: ambiguous ORT_VERSION in step",
            ),
            (
                f'- run: |\n    ORT_VERSION="--version 1.0" && {tail}',
                ":2: ambiguous ORT_VERSION in step",
            ),
            (
                f'- run: |\n    ORT_VERSION="1.0" {tail}',
                ":2: ambiguous ORT_VERSION in step",
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                findings = guard.scan_file(workflow, packages)[0]
                self.assertEqual(findings, [f"{workflow}{expected}"])

    def test_nuget_package_identity(self) -> None:
        workflow = Path(self.temp.name) / "downloads.yml"
        address = "https://api.nuget.org/v3-flatcontainer/"
        cases = (
            (f"curl {address}microsoft.ml.onnxruntime/file", guard.YAML_PARSE_FINDING),
            (
                f"env:\n    ORT_PACKAGE: microsoft.ml.onnxruntime\n  run: curl {address}${{ORT_PACKAGE}}/file",
                "must use helper",
            ),
            (
                "- name: dl\n  env:\n    ORT: microsoft.ml.onnxruntime\n"
                f'  run: curl {address}"${{ORT}}"/file',
                "ONNX Runtime download must use helper",
            ),
            (
                "- name: dl\n  env:\n    ORT: microsoft.ml.onnxruntime\n"
                f'  run: curl {address}"$ORT"/file',
                "ONNX Runtime download must use helper",
            ),
            (
                f'- run: curl {address}"microsoft.ml".onnxruntime/file',
                guard.MARKER_SPLIT_FINDING,
            ),
            (
                f"- run: curl {address}'microsoft.ml'.onnxruntime/file",
                guard.MARKER_SPLIT_FINDING,
            ),
            (f'- run: curl {address}"$(cat pkg)"/file', "NuGet download with unresolved package"),
            (f"run: wget {address}$UNKNOWN/file", "NuGet download with unresolved package"),
            (
                f"OTHER: unrelated\n  run: curl {address}$OTHER/file",
                "NuGet download with unresolved package",
            ),
            (f"run: curl {address}other.package/file", None),
            (f"# curl {address}${{UNKNOWN}}/file", None),
            (f"env:\n    OTHER: unrelated\n  run: curl {address}$OTHER/file", None),
            (f'env:\n    OTHER: unrelated\n  run: curl {address}"$OTHER"/file', None),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                body = text if text.startswith("- ") else f"- name: download\n  {text}"
                workflow.write_text(f"{body}\n", encoding="utf-8")
                findings = guard.scan_file(workflow, {})[0]
                if expected:
                    self.assertIn(expected, "\n".join(findings))
                else:
                    self.assertEqual(findings, [])

    def test_download_checks_only_the_referenced_package_binding(self) -> None:
        workflow = Path(self.temp.name) / "packages.yml"
        step = (
            "- name: download\n  env:\n    ORT: microsoft.ml.onnxruntime\n"
            "    OTHER: unrelated.package\n  run: curl https://api.nuget.org/v3-flatcontainer/"
        )
        workflow.write_text(step + "${OTHER}/file\n", encoding="utf-8")
        self.assertEqual(guard.scan_file(workflow, {})[0], [])
        workflow.write_text(step + "${ORT}/file\n", encoding="utf-8")
        self.assertEqual(
            guard.scan_file(workflow, {})[0],
            [f"{workflow}:5: ONNX Runtime download must use helper"],
        )

        workflow.write_text(
            step + "${OTHER}/file https://api.nuget.org/v3-flatcontainer/$ORT/file\n"
        )
        self.assertEqual(
            guard.scan_file(workflow, {})[0],
            [f"{workflow}:5: ONNX Runtime download must use helper"],
        )
        workflow.write_text(step.replace("unrelated.package", "$SOURCE") + "${OTHER}/file\n")
        self.assertEqual(
            guard.scan_file(workflow, {})[0],
            [f"{workflow}:5: NuGet download with unresolved package"],
        )

    def test_container_sources_and_pins(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        for keyword in ("ARG", "ENV"):
            helper = (
                f"{keyword} ORT_VERSION={{version}}\n"
                "RUN python3 scripts/ci/ort_nuget_install.py --package cpu " + chr(92) + "\n"
                '    --version "${{ORT_VERSION}}" --prefix /usr/local\n'
            )
            container.write_text(helper.format(version="1.30.0"))
            self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
            container.write_text(helper.format(version="1.99.0"))
            self.assertEqual(
                guard.check_tarball_pins(files=[container]),
                (1, [f"{container}:2: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
            )
        for command in (
            "RUN curl https://github.com/microsoft/onnxruntime/releases/download/v1/file\n",
            "RUN curl https://github.com/microsoft/onnxruntime/releases/\\\n    download/v1/file\n",
            "RUN curl https://api.nuget.org/v3-flatcontainer/\\\n    microsoft.ml.onnxruntime/file\n",
        ):
            container.write_text(command)
            rc, findings = guard.check_tarball_pins(files=[container])
            self.assertEqual(rc, 1, findings)
            self.assertIn(f"{container}:1:", "\n".join(findings))

    def test_container_continuation_comment_helper_accepted(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py \\\n"
            "    # comment\n"
            "    --package cpu \\\n"
            '    --version "${ORT_VERSION}" --prefix /usr/local \\\n'
            "    && ldconfig\n"
        )
        self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))

    def test_container_helper_parse_rejects_token_count_mismatch(self) -> None:
        """The parser refuses inputs whose fused/command helper-token counts disagree."""
        call = "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0"
        self.assertIsNone(
            guard._parse_container_helper_instruction(
                "RUN ldconfig", "RUN ldconfig # ort_nuget_install.py"
            ),
            "a helper token only in a fused comment is not a helper call",
        )
        self.assertIsNone(
            guard._parse_container_helper_instruction(call, call + " # ort_nuget_install.py"),
            "a fused comment token must match the helper token count",
        )
        overcounted = (
            "RUN python3 scripts/ci/ort_nuget_install.py --version 1.30.0"
            " --prefix /o/ort_nuget_install.py"
        )
        self.assertIsNone(
            guard._parse_container_helper_instruction(overcounted, overcounted),
            "a helper token inside a flag value must not satisfy the token count",
        )

    def test_container_continuation_comment_split_release_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "RUN set -eux \\\n"
            "    # comment\n"
            "    && curl -fsSL https://github.com/microsoft/onnxruntime/releases/\\\n"
            "        download/v1.30.0/ort.tgz\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: old ONNX Runtime release source forbidden"]),
        )

    def test_container_add_continuation_split_release_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ADD https://github.com/microsoft/onnxruntime/releases/\\\n"
            "    # comment\n"
            "    download/v1.30.0/ort.tgz /tmp/ort.tgz\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: old ONNX Runtime release source forbidden"]),
        )

    def test_container_inline_version_override_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN ORT_VERSION=1.99.0 python3 scripts/ci/ort_nuget_install.py"
            ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n'
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:2: {SHAPE_FINDING}"]),
        )

    def test_container_continued_inline_version_override_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN ORT_VERSION=1.99.0 \\\n"
                '    python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                3,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN true \\\n"
                "    && ORT_VERSION=1.99.0 \\\n"
                '    python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                4,
            ),
        )
        for text, line_no in cases:
            with self.subTest(line_no=line_no):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:{line_no}: {SHAPE_FINDING}"]),
                )

    def test_container_quoted_hash_before_split_release_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        for step_arg in ('"step #1"', "'step #1'"):
            with self.subTest(step_arg=step_arg):
                container.write_text(
                    f"RUN echo {step_arg} \\\n"
                    "    && curl -fsSL https://github.com/microsoft/onnxruntime/releases/\\\n"
                    "        download/v1.30.0/ort.tgz\n"
                )
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:1: old ONNX Runtime release source forbidden"]),
                )

    def test_container_continuation_blank_line_split_release_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "RUN set -eux \\\n"
            "\n"
            "    && curl -fsSL https://github.com/microsoft/onnxruntime/releases/\\\n"
            "        download/v1.30.0/ort.tgz\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: old ONNX Runtime release source forbidden"]),
        )

    def test_container_accepted_comments_and_pinned_override(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py \\\n"
            "    --package cpu \\\n"
            "    # comment between continued lines\n"
            '    --version "${ORT_VERSION}" --prefix /usr/local\n',
            "# https://github.com/microsoft/onnxruntime/releases/download/v1.30.0/ort.tgz\n"
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
        )
        for text in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))

    def test_container_pinned_inline_prefix_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN ORT_VERSION=1.30.0 \\\n"
                '    python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                3,
            ),
            (
                "ARG ORT_VERSION=1.99.0\n"
                "RUN ORT_VERSION=1.30.0 \\\n"
                '    python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                3,
            ),
            (
                "ARG ORT_VERSION=1.99.0\n"
                "RUN ORT_VERSION=1.30.0"
                ' python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                2,
            ),
        )
        for text, line_no in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:{line_no}: {SHAPE_FINDING}"]),
                )

    def test_container_first_line_and_eof_without_newline_boundaries(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0 --prefix /usr/local\n"
        )
        self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        container.write_text(
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0 --prefix /usr/local\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
        )
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu \\\n"
            '    --version "${ORT_VERSION}" --prefix /usr/local'
        )
        self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN ORT_VERSION=1.99.0 \\\n"
            '    python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local'
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:3: {SHAPE_FINDING}"]),
        )

    def test_container_continuation_line_limit_boundary(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        call = "    && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0 --prefix /usr/local\n"
        at_limit = (
            "RUN ldconfig \\\n" + "    && ldconfig \\\n" * (guard.MAX_COMMAND_LINES - 2) + call
        )
        container.write_text(at_limit)
        self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        over_limit = (
            "RUN ldconfig \\\n" + "    && ldconfig \\\n" * (guard.MAX_COMMAND_LINES - 1) + call
        )
        container.write_text(over_limit)
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: container command continuation exceeds limit"]),
        )

    def test_container_second_helper_call_unpinned_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        two_lines = (
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a \\\n'
            " && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0 --prefix /b\n"
        )
        one_line = (
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a'
            " && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0 --prefix /b\n"
        )
        for text, line_no in ((two_lines, 3), (one_line, 2)):
            with self.subTest(line_no=line_no):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (
                        1,
                        [f"{container}:{line_no}: unpinned ORT_VERSION '1.99.0' for package 'cpu'"],
                    ),
                )

    def test_container_first_helper_call_unpinned_second_pinned_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0 --prefix /a \\\n"
            ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /b\n'
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:2: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
        )

    def test_container_standalone_and_export_binding_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN ORT_VERSION=1.99.0"
                ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a\n',
                2,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN export ORT_VERSION=1.99.0"
                ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a\n',
                2,
            ),
            (
                "RUN ORT_VERSION=1.99.0 \\\n"
                " && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0 --prefix /a \\\n"
                ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /b\n',
                3,
            ),
            (
                "RUN export ORT_VERSION=1.99.0 \\\n"
                " && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0 --prefix /a \\\n"
                ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /b\n',
                3,
            ),
        )
        for text, line_no in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (
                        1,
                        [f"{container}:{line_no}: unpinned ORT_VERSION '1.99.0' for package 'cpu'"],
                    ),
                )

    def test_container_measured_bypass_shapes_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN sh -c 'ORT_VERSION=1.99.0 python3 scripts/ci/ort_nuget_install.py"
                ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local\'\n',
                2,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN sh -c 'ORT_VERSION=1.99.0 && python3 scripts/ci/ort_nuget_install.py"
                ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local\'\n',
                2,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN (ORT_VERSION=1.99.0 && python3 scripts/ci/ort_nuget_install.py"
                ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local)\n',
                2,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN --mount=type=cache,target=/tmp/cache ORT_VERSION=1.99.0 \\\n"
                "&& python3 scripts/ci/ort_nuget_install.py --package cpu"
                ' --version "${ORT_VERSION}" --prefix /usr/local\n',
                3,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN python3 scripts/ci/ort_nuget_install.py --package cpu"
                ' --version "${ORT_VERSION}" --prefix /a \\\n'
                "& python3 scripts/ci/ort_nuget_install.py --package cpu"
                " --version 1.99.0 --prefix /b\n",
                2,
            ),
            (
                "RUN python3 scripts/ci/ort_nuget_install.py --package cpu"
                " --version 1.30.0 --version 1.99.0 --prefix /usr/local\n",
                1,
            ),
        )
        for text, line_no in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:{line_no}: {SHAPE_FINDING}"]),
                )

    def test_container_non_canonical_shapes_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cmd = "python3 scripts/ci/ort_nuget_install.py --package cpu"
        cases = (
            (
                'RUN ["python3", "scripts/ci/ort_nuget_install.py", "--package", "cpu",'
                ' "--version", "1.30.0", "--prefix", "/usr/local"]\n',
                1,
            ),
            (f"RUN <<EOF\n{cmd} --version 1.30.0 --prefix /usr/local\nEOF\n", 2),
            (f"RUN <<EOF \\\n{cmd} --version 1.30.0 --prefix /usr/local\n", 2),
            (
                f'ARG ORT_VERSION=1.30.0\nRUN false || {cmd} --version "${{ORT_VERSION}}" --prefix /usr/local\n',
                2,
            ),
            (
                f'ARG ORT_VERSION=1.30.0\nRUN export ORT_VERSION=1.30.0; {cmd} --version "${{ORT_VERSION}}" --prefix /usr/local\n',
                2,
            ),
            (f"RUN {cmd} --version $(echo 1.30.0) --prefix /usr/local\n", 1),
            (
                f'ARG ORT_VERSION=1.30.0\nRUN env ORT_VERSION=1.99.0 {cmd} --version "${{ORT_VERSION}}" --prefix /usr/local\n',
                2,
            ),
            (
                f'RUN : ${{ORT_VERSION:=1.99.0}} && {cmd} --version "${{ORT_VERSION}}" --prefix /usr/local\n',
                1,
            ),
            (f"RUN unset ORT_VERSION && {cmd} --version 1.30.0 --prefix /usr/local\n", 1),
            (f"RUN eval true && {cmd} --version 1.30.0 --prefix /usr/local\n", 1),
            (f"RUN {cmd} --version 1.30.0 --prefix /usr/local --unknown-flag val\n", 1),
            (f"RUN {cmd} --package gpu --version 1.30.0 --prefix /usr/local\n", 1),
        )
        for text, line_no in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:{line_no}: {SHAPE_FINDING}"]),
                )

    def test_container_canonical_shapes_and_installer_flags_accepted(self) -> None:
        installer_src = (ROOT / "scripts/ci/ort_nuget_install.py").read_text(encoding="utf-8")
        installer_flags = set(re.findall(r'add_argument\("(--[a-z-]+)"', installer_src))
        self.assertEqual(installer_flags, getattr(guard, "HELPER_FLAGS", set()))
        sample_values = {
            "--package": "cpu",
            "--version": "1.30.0",
            "--prefix": "/usr/local",
            "--pkgconfig-dir": "/usr/local/lib/pkgconfig",
            "--cache-dir": "/var/cache/ort",
            "--print-pin": "1.30.0",
        }
        self.assertEqual(set(sample_values), installer_flags)
        container_flags = sorted(installer_flags - {"--print-pin"})
        all_flags = " ".join(f"{flag} {sample_values[flag]}" for flag in container_flags)
        container = Path(self.temp.name) / "Containerfile"
        positives = (
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu \\\n"
            '    --version "${ORT_VERSION}" --prefix /usr/local\n',
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0 --prefix /usr/local\n",
            "RUN python3 scripts/ci/ort_nuget_install.py --version 1.30.0 --package cpu --prefix /usr/local\n",
            "RUN ORT_VERSION=1.30.0"
            ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
            "RUN export ORT_VERSION=1.30.0"
            ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a \\\n'
            " && python3 scripts/ci/ort_nuget_install.py --package gpu --version 1.22.0 --prefix /b\n",
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu \\\n"
            "    # comment between continued lines\n"
            '    --version "${ORT_VERSION}" --prefix /usr/local\n',
            f"RUN python3 scripts/ci/ort_nuget_install.py {all_flags}\n",
        )
        for text in positives:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        container.write_text(
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu"
            " --version 1.30.0 --print-pin 1.99.0 --prefix /usr/local\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: {SHAPE_FINDING}"]),
        )

    def test_container_indirect_helper_forms_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN . /vars && python3 scripts/ci/ort_nuget_install.py"
                ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                2,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN source /vars && python3 scripts/ci/ort_nuget_install.py"
                ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                2,
            ),
            (
                "RUN python3 scripts/ci/ort_nuget_install.py --package cpu"
                " --version 1.30.0 --print-pin 1.99.0 --prefix /usr/local\n",
                1,
            ),
            (
                "RUN python3 -m scripts.ci.ort_nuget_install --package cpu"
                " --version 1.99.0 --prefix /usr/local\n",
                1,
            ),
            (
                "ARG ORT_VERSION=1.30.0\n"
                "RUN set -eux && python3 scripts/ci/ort_nuget_install.py"
                ' --package cpu --version "${ORT_VERSION}" --prefix /usr/local\n',
                2,
            ),
        )
        for text, line_no in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:{line_no}: {SHAPE_FINDING}"]),
                )
        controls = (
            "ARG ORT_VERSION=1.30.0\n"
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu"
            ' --version "${ORT_VERSION}" --prefix /usr/local && ldconfig\n',
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu"
            " --version 1.30.0 --prefix /usr/local && ldconfig\n",
        )
        for text in controls:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        container.write_text(
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0\n"
        )
        self.assertNotEqual(guard.check_tarball_pins(files=[container])[0], 0)

    def test_container_comment_with_helper_token_before_call(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN ldconfig \\\n"
            "    # ort_nuget_install.py comment between continued lines\n"
            '    && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a\n'
        )
        self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a \\\n'
            "    # ort_nuget_install.py comment between continued lines\n"
            "    && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0 --prefix /b\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:4: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
        )

    def test_container_inline_assignment_first_call_only_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            "RUN ORT_VERSION=1.99.0 python3 scripts/ci/ort_nuget_install.py"
            ' --package cpu --version "${ORT_VERSION}" --prefix /a \\\n'
            ' && python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /b\n'
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:2: {SHAPE_FINDING}"]),
        )

    def test_container_multiple_pinned_calls_and_continued_version_accepted(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        cases = (
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a \\\n'
            " && python3 scripts/ci/ort_nuget_install.py --package gpu --version 1.22.0 --prefix /b\n",
            "RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.30.0 \\\n"
            "--prefix /usr/local\n",
        )
        for text in cases:
            with self.subTest(text=text):
                container.write_text(text)
                self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))

    def test_container_three_calls_middle_unpinned_refused(self) -> None:
        container = Path(self.temp.name) / "Containerfile"
        container.write_text(
            "ARG ORT_VERSION=1.30.0\n"
            'RUN python3 scripts/ci/ort_nuget_install.py --package cpu --version "${ORT_VERSION}" --prefix /a \\\n'
            " && python3 scripts/ci/ort_nuget_install.py --package cpu --version 1.99.0 --prefix /b \\\n"
            " && python3 scripts/ci/ort_nuget_install.py --package gpu --version 1.22.0 --prefix /c\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:3: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
        )

    def test_cba_guard(self) -> None:
        tmp_path = Path(self.temp.name)
        source = (ROOT / "dev/Containerfile").read_text(encoding="utf-8")
        container = tmp_path / "Containerfile"
        container.write_text(source, encoding="utf-8")
        assert guard.check_tarball_pins(files=[container])[0] == 0

    def test_cba_digest_and_order_boundaries(self) -> None:
        tmp_path = Path(self.temp.name)
        container = tmp_path / "Containerfile"
        pin = "a" * 64
        check = "    && sha256sum --check /tmp/check \\\n"
        extract = "    && tar -xzf /tmp/cba.tar.gz \\\n"
        source = (
            f"ARG CLANGBUILDANALYZER_SHA256={pin}\n"
            "RUN curl https://github.com/aras-p/ClangBuildAnalyzer/archive/v1.tar.gz \\\n"
            + check
            + extract
            + "    && true\n"
        )
        for mutated, finding in (
            (
                source.replace("CLANGBUILDANALYZER_SHA256=", "REMOVED="),
                "missing CLANGBUILDANALYZER_SHA256",
            ),
            (source.replace(pin, "a" * 63), "malformed CLANGBUILDANALYZER_SHA256"),
            (source.replace(check, ""), "missing sha256sum --check"),
            (source.replace(check + extract, extract + check), "tar extraction occurs before"),
        ):
            container.write_text(mutated, encoding="utf-8")
            rc, findings = guard.check_tarball_pins(files=[container])
            assert rc == 1
            assert finding in "\n".join(findings)

    def test_package_argument_forms_and_literal_version(self) -> None:
        workflow = Path(self.temp.name) / "test.yml"
        for arg in ('--package "gpu"', "--package 'gpu'", "--package gpu", "--package=gpu"):
            workflow.write_text(
                f'- name: install\n  env:\n    ORT_VERSION: "1.29.0"\n'
                f'  run: python3 scripts/ci/ort_nuget_install.py {arg} --version "${{ORT_VERSION}}"\n'
            )
            rc, findings = guard.check_tarball_pins(files=[workflow])
            self.assertEqual(rc, 1)
            self.assertIn("package 'gpu'", "\n".join(findings))
        workflow.write_text(
            '- name: install\n  env:\n    ORT_VERSION: "1.29.0"\n'
            "  run: python3 scripts/ci/ort_nuget_install.py --version 1.99.0\n"
        )
        self.assertIn("1.99.0", "\n".join(guard.check_tarball_pins(files=[workflow])[1]))

    def test_pin_schema_and_targeted_scan(self) -> None:
        root = Path(self.temp.name)
        pins = root / "scripts/ci/ort-nuget-pins.json"
        pins.parent.mkdir(parents=True)
        workflow = root / "test.yaml"
        workflow.write_text("- run: python3 scripts/ci/ort_nuget_install.py --version 1.0\n")
        pkg: dict[str, Any] = {
            "source": "https://example.test",
            "header_dir": "headers",
            "libraries": ["lib"],
            "versions": {"1.0": {"sha256": "a" * 64, "size": 1}},
        }
        for field in ("source", "header_dir", "libraries", "versions"):
            broken = dict(pkg)
            broken.pop(field)
            pins.write_text(json.dumps({"packages": {"cpu": broken}}))
            rc, findings = guard.check_tarball_pins(root=root, files=[workflow])
            self.assertEqual(rc, 1)
            self.assertIn(field, "\n".join(findings))
        pins.write_text(json.dumps({"packages": None, "versions": pkg["versions"]}))
        rc, findings = guard.check_tarball_pins(root=root, files=[workflow])
        self.assertEqual(rc, 1)
        self.assertIn("missing packages table", "\n".join(findings))
        invalid_values: tuple[Any, ...] = (None, [], "bad")
        for invalid in invalid_values:
            broken = dict(pkg, versions=invalid)
            pins.write_text(json.dumps({"packages": {"cpu": broken}}))
            rc, findings = guard.check_tarball_pins(root=root, files=[workflow])
            self.assertEqual(rc, 1)
            self.assertIn("missing versions", "\n".join(findings))
        pkg["versions"]["1.0"]["size"] = 0
        pins.write_text(json.dumps({"packages": {"cpu": pkg}}))
        self.assertIn(
            "invalid size", "\n".join(guard.check_tarball_pins(root=root, files=[workflow])[1])
        )

    def test_comments_and_unrelated_packages(self) -> None:
        workflow = Path(self.temp.name) / "test.yml"
        workflow.write_text(
            "# curl https://example.test/microsoft.ml.onnxruntime.nupkg\n"
            "run: curl https://example.test/unrelated.nupkg # microsoft.ml.onnxruntime\n"
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow])[0], 0)

    def test_ort_archive_order_and_discovery(self) -> None:
        root = Path(self.temp.name)
        pins = root / "scripts/ci/ort-nuget-pins.json"
        pins.parent.mkdir(parents=True)
        pins.write_text((ROOT / "scripts/ci/ort-nuget-pins.json").read_text())
        container = root / "Containerfile"
        container.write_text(
            "RUN curl https://github.com/microsoft/onnxruntime/releases/download/v1/file\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(root=root),
            (1, [f"{container}:1: old ONNX Runtime release source forbidden"]),
        )
        container.unlink()
        workflows = root / ".github/workflows"
        workflows.mkdir(parents=True)
        workflow = workflows / "test.yaml"
        workflow.write_text(
            "run: curl https://github.com/microsoft/onnxruntime/releases/download/v1/file\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(root=root),
            (1, [f"{workflow}:1: old ONNX Runtime release source forbidden"]),
        )

    def test_workflow_rebind_after_and_refused(self) -> None:
        workflow = Path(self.temp.name) / "rebind_and.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        call = '    python3 ort_nuget_install.py --version "$ORT_VERSION"\n'
        for header, line_no in (
            ('- name: install\n  env:\n    ORT_VERSION: "1.0"\n  run: |\n', 6),
            ("- name: install\n  run: |\n", 4),
        ):
            workflow.write_text(header + '    true && ORT_VERSION="$(cat v)"\n' + call)
            self.assertEqual(
                guard.scan_file(workflow, packages)[0],
                [f"{workflow}:{line_no}: ambiguous ORT_VERSION in step"],
            )

    def test_workflow_export_after_and_refused(self) -> None:
        workflow = Path(self.temp.name) / "export_and.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        call = '    python3 ort_nuget_install.py --version "$ORT_VERSION"\n'
        for header, line_no in (
            ('- name: install\n  env:\n    ORT_VERSION: "1.0"\n  run: |\n', 6),
            ("- name: install\n  run: |\n", 4),
        ):
            workflow.write_text(header + "    true && export ORT_VERSION=1.0\n" + call)
            self.assertEqual(
                guard.scan_file(workflow, packages)[0],
                [f"{workflow}:{line_no}: ambiguous ORT_VERSION in step"],
            )

    def test_workflow_read_ort_version_refused(self) -> None:
        workflow = Path(self.temp.name) / "read_var.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        call = '    python3 ort_nuget_install.py --version "$ORT_VERSION"\n'
        for rebind in (
            "    read ORT_VERSION\n",
            "    declare ORT_VERSION=1.0\n",
            "    printf -v ORT_VERSION 1.0\n",
        ):
            for header, line_no in (
                ('- name: install\n  env:\n    ORT_VERSION: "1.0"\n  run: |\n', 6),
                ("- name: install\n  run: |\n", 4),
            ):
                workflow.write_text(header + rebind + call)
                self.assertEqual(
                    guard.scan_file(workflow, packages)[0],
                    [f"{workflow}:{line_no}: ambiguous ORT_VERSION in step"],
                )

    def test_workflow_echo_prefix_binding_refused(self) -> None:
        workflow = Path(self.temp.name) / "echo_prefix.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        workflow.write_text(
            '- run: ORT_VERSION=1.0 echo ok && python3 ort_nuget_install.py --version "$ORT_VERSION"\n'
        )
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:1: ambiguous ORT_VERSION in step"],
        )

    def test_workflow_inline_prefix_binding_refused(self) -> None:
        workflow = Path(self.temp.name) / "inline_prefix.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        workflow.write_text(
            '- run: ORT_VERSION=1.0 python3 ort_nuget_install.py --version "$ORT_VERSION"\n'
        )
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:1: ambiguous ORT_VERSION in step"],
        )

    def test_workflow_quoted_hash_before_unpinned_call_refused(self) -> None:
        workflow = Path(self.temp.name) / "quoted_hash.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        workflow.write_text(
            _literal_run('- run: echo "step #1" && python3 ort_nuget_install.py --version 9.9\n')
        )
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:2: unpinned ORT_VERSION '9.9' for package 'cpu'"],
        )

    def test_workflow_escaped_space_before_hash_boundary(self) -> None:
        workflow = Path(self.temp.name) / "escaped_space_hash.yml"
        dl = "https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/9.9/microsoft.ml.onnxruntime.9.9.nupkg"
        workflow.write_text(f"- run: |\n    echo a\\ #b; curl -L {dl}\n", encoding="utf-8")
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:2: ONNX Runtime download must use helper"]),
        )
        workflow.write_text(
            '- name: install\n  env:\n    ORT_VERSION: "1.30.0"\n  run: |\n'
            "    echo a\\ #b; ORT_VERSION=1.99.0\n"
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/onnxruntime\n",
            encoding="utf-8",
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:6: ambiguous ORT_VERSION in step"]),
        )
        workflow.write_text(f"- run: |\n    echo a\\\\ #b; curl -L {dl}\n", encoding="utf-8")
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:2: comment boundary before ONNX Runtime marker not provable"]),
        )
        workflow.write_text(f"- run: echo a #b; curl -L {dl}\n", encoding="utf-8")
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text(
            '- name: install\n  env:\n    ORT_VERSION: "1.30.0"\n  run: |\n'
            "    echo a\\\\ #b; ORT_VERSION=1.99.0\n"
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/onnxruntime\n",
            encoding="utf-8",
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:6: ambiguous ORT_VERSION in step"]),
        )
        workflow.write_text(
            '- name: install\n  env:\n    ORT_VERSION: "1.30.0"\n  run: |\n'
            "    echo a #b; ORT_VERSION=1.99.0\n"
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/onnxruntime\n",
            encoding="utf-8",
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))

    def test_workflow_command_substitution_boundary_refused(self) -> None:
        workflow = Path(self.temp.name) / "cmd_sub.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        for line, expected in (
            (
                "- run: echo $(printf '%s' #1) && python3 ort_nuget_install.py --version 9.9\n",
                "unpinned ORT_VERSION '9.9' for package 'cpu'",
            ),
            (
                "- run: echo ${STEP_NAME:- #1} && python3 ort_nuget_install.py --version 9.9\n",
                "unpinned ORT_VERSION '9.9' for package 'cpu'",
            ),
            (
                "- run: python3 ort_nuget_install.py --version 1.0 --prefix $(echo /a; echo /b)\n",
                "invalid ort_nuget_install.py arguments in step",
            ),
        ):
            workflow.write_text(_literal_run(line))
            self.assertEqual(guard.scan_file(workflow, packages)[0], [f"{workflow}:2: {expected}"])

    def test_workflow_backtick_boundary_refused(self) -> None:
        workflow = Path(self.temp.name) / "backticks.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        for line, expected in (
            (
                "- run: echo `printf '%s' #1` && python3 ort_nuget_install.py --version 9.9\n",
                "unpinned ORT_VERSION '9.9' for package 'cpu'",
            ),
            (
                "- run: python3 ort_nuget_install.py --version 1.0 --prefix `echo /a && echo /b`\n",
                "invalid ort_nuget_install.py arguments in step",
            ),
        ):
            workflow.write_text(_literal_run(line))
            self.assertEqual(guard.scan_file(workflow, packages)[0], [f"{workflow}:2: {expected}"])

    def test_workflow_prefix_package_flag_refused(self) -> None:
        workflow = Path(self.temp.name) / "prefix_pkg.yml"
        packages: dict[str, dict[str, Any]] = {
            "cpu": {"versions": {"1.0": {}}},
            "gpu": {"versions": {"2.0": {}}},
        }
        workflow.write_text(
            '- run: FOO="--package cpu" python3 ort_nuget_install.py --package gpu --version 1.0\n'
        )
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:1: unpinned ORT_VERSION '1.0' for package 'gpu'"],
        )

    def test_workflow_duplicate_version_flag_refused(self) -> None:
        workflow = Path(self.temp.name) / "dup_ver.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        workflow.write_text("- run: python3 ort_nuget_install.py --version 1.0 --version 9.9\n")
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:1: invalid ort_nuget_install.py arguments in step"],
        )

    def test_workflow_default_expansion_version_refused(self) -> None:
        workflow = Path(self.temp.name) / "default_ver.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}}}}
        for arg in ("${ORT_VERSION:-1.0}", '"${ORT_VERSION:-1.0}"'):
            workflow.write_text(
                '- name: install\n  env:\n    ORT_VERSION: "1.0"\n'
                f"  run: python3 scripts/ci/ort_nuget_install.py --version {arg}\n"
            )
            self.assertEqual(
                guard.scan_file(workflow, packages)[0],
                [f"{workflow}:4: invalid ort_nuget_install.py arguments in step"],
            )

    def test_workflow_env_and_whole_line_two_sites_refused(self) -> None:
        workflow = Path(self.temp.name) / "two_sites.yml"
        for assign in ("    ORT_VERSION=1.22.0\n", '    export ORT_VERSION="1.22.0"\n'):
            workflow.write_text(
                '- name: Install ORT\n  env:\n    ORT_VERSION: "1.22.0"\n  run: |\n'
                + assign
                + '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
                " --prefix /opt/onnxruntime\n"
            )
            self.assertEqual(
                guard.check_tarball_pins(files=[workflow]),
                (1, [f"{workflow}:6: ambiguous ORT_VERSION in step"]),
            )

    def test_nuget_download_multiple_or_noncanonical_sites_refused(self) -> None:
        workflow = Path(self.temp.name) / "nuget_sites.yml"
        url = "https://api.nuget.org/v3-flatcontainer/${OTHER}/file"
        for body, line_no in (
            (
                "- name: dl\n  env:\n    OTHER: unrelated\n  run: |\n"
                f"    OTHER=unrelated\n    curl {url}\n",
                6,
            ),
            (f"- name: dl\n  run: |\n    true && OTHER=unrelated\n    curl {url}\n", 4),
            (f"- name: dl\n  run: |\n    read OTHER\n    curl {url}\n", 4),
        ):
            workflow.write_text(body)
            self.assertEqual(
                guard.scan_file(workflow, {})[0],
                [f"{workflow}:{line_no}: NuGet download with unresolved package"],
            )

    def test_nuget_rules_follow_the_url_host(self) -> None:
        """Apply NuGet path rules only when the URL host is nuget.org or a subdomain."""
        workflow = Path(self.temp.name) / "nuget_host.yml"
        unres = "NuGet download with unresolved package"
        split = guard.MARKER_SPLIT_FINDING
        pkg = "v3-flatcontainer/$PKG/1.0/x.nupkg"
        cases: tuple[tuple[str, str], ...] = (
            ("https://example.test/docs/nuget.org/../readme", ""),
            ("https://example.test/api.nuget.org/v3-flatcontainer/$PKG/1.0/x", ""),
            ("https://evil.test/@api.nuget.org/v3-flatcontainer/$PKG/1.0/x", ""),
            ("https://api.nuget.org.evil.test/v3-flatcontainer/$PKG/1.0/x", ""),
            ("https://api.nuget.org/v3-flatcontainer/../x", unres),
            (f"https://api.nuget.org/{pkg}", unres),
            (f"https://API.NuGet.org./{pkg}", unres),
            (f"https://api.nuget.org:443/{pkg}", unres),
            (f"https://u:p@api.nuget.org/{pkg}", unres),
            (f"https:\\/\\/api.nuget.org/{pkg}", unres),
            (f'https://api."nuget".org/{pkg}', split),
            (f"api.nuget.org/{pkg}", unres),
            ("https://www.nuget.org/api/v2/package/$PKG/1.0", unres),
            ("https://mirror.test/microsoft.ml.onnx\\runtime.9.9.nupkg", split),
        )
        for label, (url, finding) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(f"- run: curl -fsSLO {url}\n", encoding="utf-8")
                expected = (1, [f"{workflow}:1: {finding}"]) if finding else (0, [])
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)
        container = Path(self.temp.name) / "Containerfile"
        for url in (
            "https://mirror.test/microsoft.ml.onnx\\runtime.9.9.nupkg",
            'https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnx"runtime"/1.0/x',
        ):
            with self.subTest(container_url=url):
                container.write_text(f"RUN curl -fsSLO {url}\n", encoding="utf-8")
                expected = (1, [f"{container}:1: ONNX Runtime download must use helper"])
                self.assertEqual(guard.check_tarball_pins(files=[container]), expected)

    def test_nuget_url_path_limit_boundary(self) -> None:
        """Accept MAX_COMMAND_LINES NuGet URLs on one line and refuse one more."""
        url = "https://api.nuget.org/v3-flatcontainer/other.pkg/1.0/a.nupkg "
        at_cap = url * guard.MAX_COMMAND_LINES
        self.assertEqual(len(guard._nuget_url_paths(at_cap) or []), guard.MAX_COMMAND_LINES)
        self.assertIsNone(guard._nuget_url_paths(at_cap + url))
        self.assertEqual(guard._nuget_url_paths("curl https://example.test/x"), [])

    def test_workflow_plain_run_scans_parsed_value(self) -> None:
        """Scan the parsed one-line plain `run` value, keeping its physical line for findings."""
        workflow = Path(self.temp.name) / "plain_run_value.yml"
        head = '- name: install\n  env:\n    ORT_VERSION: "1.30.0"\n  run: '
        call = (
            'python3 scripts/ci/ort_nuget_install.py --version "1.30.0" --prefix /opt/onnxruntime'
        )
        dl = "https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/9.9/microsoft.ml.onnxruntime.9.9.nupkg"
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            (f"{head}{call} # ort_nuget_install.py is pinned here\n", (0, [])),
            (f"{head}{call}\n", (0, [])),
            (f"- run: echo a\\ #b; curl -L {dl}\n", (0, [])),
            (
                f"{head}curl -L {dl} # note\n",
                (1, [f"{workflow}:4: ONNX Runtime download must use helper"]),
            ),
            (
                '- {run: echo "a" } # ort_nuget_install.py\n',
                (1, [f"{workflow}:1: comment boundary before ONNX Runtime marker not provable"]),
            ),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)

    def test_workflow_plain_run_comment_holds_no_binding(self) -> None:
        """Count plain `run` binding sites on the parsed value; script assignments and block comments still count."""
        workflow = Path(self.temp.name) / "plain_run_binding.yml"
        head = '- name: install\n  env:\n    ORT_VERSION: "{ver}"\n  run: '
        call = 'python3 scripts/ci/ort_nuget_install.py --version "$ORT_VERSION" --prefix /opt/ort'
        note = " # ORT_VERSION comes from env\n"
        ambiguous = "ambiguous ORT_VERSION in step"
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            (head.format(ver="1.30.0") + call + note, (0, [])),
            (head.format(ver="1.30.0") + call + " # ORT_VERSION=1.99.0 is not read\n", (0, [])),
            (
                head.format(ver="1.99.0") + call + note,
                (1, [f"{workflow}:4: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
            ),
            (
                head.format(ver="1.30.0") + "ORT_VERSION=1.99.0 " + call + note,
                (1, [f"{workflow}:4: {ambiguous}"]),
            ),
            (
                head.format(ver="1.30.0") + "|\n    " + call + note,
                (1, [f"{workflow}:5: {ambiguous}"]),
            ),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)

    def test_workflow_helper_continuation_limits(self) -> None:
        workflow = Path(self.temp.name) / "continuation_limit.yml"
        head = "- run: |\n    python3 scripts/ci/ort_nuget_install.py --version 1.30.0 \\\n"
        tail = "      --prefix /opt/onnxruntime\n"
        workflow.write_text(head + "      \\\n" * (guard.MAX_COMMAND_LINES - 2) + tail)
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text(head + "      \\\n" * (guard.MAX_COMMAND_LINES - 1) + tail)
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:2: helper command continuation exceeds limit"]),
        )
        call = (
            "python3 scripts/ci/ort_nuget_install.py --version 1.30.0 --prefix /opt/onnxruntime\n"
        )
        workflow.write_text("- run: " + "true; " * (guard.MAX_STEP_LINES - 1) + call)
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text("- run: " + "true; " * guard.MAX_STEP_LINES + call)
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:1: helper command continuation exceeds limit"]),
        )

    def test_workflow_step_binding_limits(self) -> None:
        workflow = Path(self.temp.name) / "step_limit.yml"
        helper_head = '- name: install\n  env:\n    ORT_VERSION: "1.30.0"\n  run: |\n'
        helper_call = (
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/onnxruntime\n"
        )
        workflow.write_text(
            helper_head + "    echo ok\n" * (guard.MAX_STEP_LINES - 5) + helper_call
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text(
            helper_head + "    echo ok\n" * (guard.MAX_STEP_LINES - 4) + helper_call
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:{guard.MAX_STEP_LINES + 1}: step binding limit exceeded"]),
        )
        nuget_head = "- name: dl\n  env:\n    OTHER: unrelated\n  run: |\n"
        nuget_call = "    curl https://api.nuget.org/v3-flatcontainer/${OTHER}/file\n"
        workflow.write_text(nuget_head + "    echo ok\n" * (guard.MAX_STEP_LINES - 5) + nuget_call)
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text(nuget_head + "    echo ok\n" * (guard.MAX_STEP_LINES - 4) + nuget_call)
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:{guard.MAX_STEP_LINES + 1}: step binding limit exceeded"]),
        )

    def test_workflow_nuget_address_limit_and_v2_package(self) -> None:
        workflow = Path(self.temp.name) / "nuget_limit.yml"
        unit = " https://api.nuget.org/v3-flatcontainer/other.pkg/file"
        workflow.write_text("run: curl" + unit * guard.MAX_COMMAND_LINES + "\n")
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text("run: curl" + unit * (guard.MAX_COMMAND_LINES + 1) + "\n")
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:1: NuGet address limit exceeded"]),
        )
        workflow.write_text(
            "run: curl https://www.nuget.org/api/v2/package/Microsoft.ML.OnnxRuntime/1.99.0\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:1: ONNX Runtime download must use helper"]),
        )
        workflow.write_text(
            "run: curl https://www.nuget.org/api/v2/package/${UNPINNED_PKG}/1.99.0\n"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:1: NuGet download with unresolved package"]),
        )
        workflow.write_text(
            "run: curl https://www.nuget.org/api/v2/package/Newtonsoft.Json/13.0.3\n"
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))

    def test_workflow_five_canonical_call_site_shapes_accepted(self) -> None:
        workflow = Path(self.temp.name) / "canonical.yml"
        sites = (
            ("1.30.0", "", ""),
            ("1.29.0", "", ""),
            ("1.22.0", "", ""),
            ("1.22.0", "", ""),
            ("1.22.0", "--package gpu ", ' --cache-dir "${RUNNER_TEMP}/ort-cache"'),
        )
        steps = [
            f"      - name: Install ORT {idx}\n"
            "        env:\n"
            f'          ORT_VERSION: "{ver}"\n'
            "        run: |\n"
            f'          python3 scripts/ci/ort_nuget_install.py {pkg}--version "${{ORT_VERSION}}" \\\n'
            f"            --prefix /opt/onnxruntime{cache}\n"
            for idx, (ver, pkg, cache) in enumerate(sites)
        ]
        workflow.write_text("jobs:\n  build:\n    steps:\n" + "".join(steps))
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))

    def test_workflow_whole_line_binding_quoted_hash_and_real_tree(self) -> None:
        workflow = Path(self.temp.name) / "whole_line.yml"
        for assign in (
            "    ORT_VERSION=1.22.0\n",
            "    export ORT_VERSION=1.22.0\n",
            "    ORT_VERSION=1.99.0\n",
        )[: guard.MAX_COMMAND_LINES]:
            workflow.write_text(
                "- name: Install ORT\n  run: |\n"
                + assign
                + '    echo "step #1"\n'
                + '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" \\\n'
                + "      --prefix /opt/onnxruntime\n"
            )
            self.assertEqual(
                guard.check_tarball_pins(files=[workflow]),
                (1, [f"{workflow}:5: ambiguous ORT_VERSION in step"]),
            )
        workflow.write_text(
            '- name: Install ORT\n  env:\n    ORT_VERSION: "1.22.0"\n  run: |\n'
            '    echo "step #1"\n'
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" \\\n'
            "      --prefix /opt/onnxruntime\n"
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        self.assertEqual(guard.check_tarball_pins(root=ROOT), (0, []))

    def test_workflow_step_env_allowlist_and_shell_bypasses(self) -> None:
        workflow = Path(self.temp.name) / "step_env_allowlist.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}, "1.30.0": {}}}}
        helper = "python3 scripts/ci/ort_nuget_install.py"
        workflow.write_text(
            "jobs:\n  t:\n    steps:\n"
            "      - name: Install ORT\n"
            "        env:\n"
            '          ORT_VERSION: "1.0"\n'
            "        run: |\n"
            f'          {helper} --version "$ORT_VERSION" --prefix /opt/a\n'
            f'          {helper} --version "${{ORT_VERSION}}" --prefix /opt/b\n'
        )
        self.assertEqual(guard.scan_file(workflow, packages)[0], [])

        failure_steps = (
            (
                "jobs:\n  t:\n    steps:\n      - run: |\n"
                "          false &&\n            ORT_VERSION=1.30.0\n"
                '          : "${ORT_VERSION:=1.99.0}"\n'
                f'          {helper} --version "${{ORT_VERSION}}" --prefix /opt/ort\n',
                f"{workflow}:8: ambiguous ORT_VERSION in step",
            ),
            (
                'env:\n  ORT_VERSION: "1.99.0"\njobs:\n  t:\n    steps:\n'
                "      - run: |\n          (\n            ORT_VERSION=1.30.0\n          )\n"
                f'          {helper} --version "${{ORT_VERSION}}" --prefix /opt/ort\n',
                f"{workflow}:10: ambiguous ORT_VERSION in step",
            ),
            (
                'env:\n  ORT_VERSION: "1.30.0"\njobs:\n  t:\n    steps:\n'
                f'      - run: {helper} --version "${{ORT_VERSION}}" --prefix /opt/ort\n',
                f"{workflow}:6: missing ORT_VERSION in step calling ort_nuget_install.py",
            ),
            (
                'jobs:\n  t:\n    steps:\n      - env:\n          ORT_VERSION: "1.30.0"\n'
                '        run: |\n          : "${ORT_VERSION:=1.99.0}"\n'
                f'          {helper} --version "${{ORT_VERSION}}" --prefix /opt/ort\n',
                f"{workflow}:8: ambiguous ORT_VERSION in step",
            ),
        )
        for text, expected in failure_steps[: guard.MAX_COMMAND_LINES]:
            with self.subTest(expected=expected):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], [expected])

    def test_workflow_scalar_env_spoof_and_nuget_rebind_refused(self) -> None:
        workflow = Path(self.temp.name) / "scalar_spoof.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        helper = "python3 scripts/ci/ort_nuget_install.py"
        failure_steps = (
            (
                "jobs:\n  t:\n    steps:\n      - run: |\n"
                '          env:\n            ORT_VERSION: "1.30.0"\n'
                f'          {helper} --version "${{ORT_VERSION}}" --prefix /opt/ort\n',
                f"{workflow}:7: ambiguous ORT_VERSION in step",
            ),
            (
                "jobs:\n  t:\n    steps:\n      - run: >-\n"
                '          env:\n            ORT_VERSION: "1.30.0"\n'
                f'          {helper} --version "${{ORT_VERSION}}" --prefix /opt/ort\n',
                f"{workflow}:4: {guard.RUN_STYLE_FINDING}",
            ),
            (
                "jobs:\n  t:\n    steps:\n      - run: |\n"
                "          false &&\n            PKG=other\n"
                '          : "${PKG:=microsoft.ml.onnxruntime}"\n'
                "          curl https://api.nuget.org/v3-flatcontainer/${PKG}/1.99.0/file\n",
                f"{workflow}:8: NuGet download with unresolved package",
            ),
        )
        for text, expected in failure_steps[: guard.MAX_COMMAND_LINES]:
            with self.subTest(expected=expected):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], [expected])

    def test_workflow_parameter_expansion_forms_and_env_indent_refused(self) -> None:
        workflow = Path(self.temp.name) / "param_forms.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        helper = (
            'python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" --prefix /opt/ort'
        )
        for expansion in (
            "${ORT_VERSION:-1.99.0}",
            "${ORT_VERSION=1.99.0}",
            "${ORT_VERSION-1.99.0}",
            "${ORT_VERSION#1.}",
            "local ORT_VERSION=1.30.0",
        )[: guard.MAX_COMMAND_LINES]:
            workflow.write_text(
                '- name: install\n  env:\n    ORT_VERSION: "1.30.0"\n  run: |\n'
                f"    echo {expansion}\n    {helper}\n"
            )
            self.assertEqual(
                guard.scan_file(workflow, packages)[0],
                [f"{workflow}:6: ambiguous ORT_VERSION in step"],
            )
        for bad_env in (
            f'- name: nested\n  env:\n    NESTED:\n      ORT_VERSION: "1.30.0"\n  run: {helper}\n',
            '- name: quote_smuggle\n  env:\n    OTHER: "\n    ORT_VERSION: 1.30.0\n    "\n'
            f"  run: {helper}\n",
            f'- name: deep_env\n  with:\n    env:\n      ORT_VERSION: "1.30.0"\n  run: {helper}\n',
        )[: guard.MAX_COMMAND_LINES]:
            workflow.write_text(bad_env)
            findings = guard.scan_file(workflow, packages)[0]
            self.assertEqual(len(findings), 1, bad_env)
            self.assertIn("ambiguous ORT_VERSION in step", findings[0])

    def test_workflow_unprovable_comment_boundary_refused(self) -> None:
        workflow = Path(self.temp.name) / "comment_boundary.yml"
        helper = "python3 scripts/ci/ort_nuget_install.py --version 9.9"
        shell_line = guard.SHELL_LINE_FINDING
        boundary = guard.COMMENT_BOUNDARY_FINDING
        failure_lines = (
            (f"- run: echo $'a\\' #b' && {helper}\n", shell_line),
            (f"- run: echo ${{FOO:-'}} #b'}} && {helper}\n", shell_line),
            ("- run: echo 'x' # https://api.nuget.org/v3-flatcontainer/other/1.0/a\n", boundary),
            ('- run: echo "x" # onnxruntime/releases/download/v1.0/a.tgz\n', boundary),
            ("- run: echo `true` # MICROSOFT.ML.ONNXRUNTIME\n", boundary),
            ("- run: echo $FOO # ort_nuget_install.py\n", boundary),
            ("- run: echo a\\\\ # ort_nuget_install.py\n", boundary),
        )
        for line, finding in failure_lines[: guard.MAX_COMMAND_LINES]:
            with self.subTest(line=line):
                workflow.write_text(_literal_run(line), encoding="utf-8")
                self.assertEqual(
                    guard.check_tarball_pins(files=[workflow]), (1, [f"{workflow}:2: {finding}"])
                )
                workflow.write_text(line, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        clean_lines = (
            "- run: echo plain text # ort_nuget_install.py --version 9.9\n",
            '- run: echo "step #1" # plain comment without marker\n',
            "- run: echo $'a\\' #b' && echo plain\n",
        )
        for line in clean_lines[: guard.MAX_COMMAND_LINES]:
            with self.subTest(line=line):
                workflow.write_text(line, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))

    def test_workflow_continuations_joined_and_even_backslashes_respected(self) -> None:
        workflow = Path(self.temp.name) / "continuations.yml"
        cases = (
            (
                "jobs:\n  t:\n    steps:\n      - run: |\n"
                "          curl -fsSL https://api.nuget.org/\\\n"
                "          v3-flatcontainer/microsoft.ml.onnxruntime/1.99.0/ort.nupkg -o ort.nupkg\n",
                f"{workflow}:5: ONNX Runtime download must use helper",
            ),
            (
                "jobs:\n  t:\n    steps:\n      - run: |\n"
                "          python3 scripts/ci/ort_nuget_\\\n"
                "          install.py --version 9.9 --prefix /opt/ort\n",
                f"{workflow}:5: unpinned ORT_VERSION '9.9' for package 'cpu'",
            ),
            (
                "jobs:\n  t:\n    steps:\n      - run: |\n"
                "          curl -fsSL https://github.com/microsoft/onnxruntime/releases/\\\n"
                "          download/v1.30.0/ort.tgz\n",
                f"{workflow}:5: old ONNX Runtime release source forbidden",
            ),
            (
                "- run: |\n    echo a\\\\\n"
                "    python3 scripts/ci/ort_nuget_install.py --version 9.9 --prefix /opt/ort\n",
                f"{workflow}:3: unpinned ORT_VERSION '9.9' for package 'cpu'",
            ),
            (
                "- run: |\n    echo a\\\\\\\n"
                "    && python3 scripts/ci/ort_nuget_install.py --version 9.9 --prefix /opt/ort\n",
                f"{workflow}:2: unpinned ORT_VERSION '9.9' for package 'cpu'",
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(expected=expected):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (1, [expected]))
        workflow.write_text(
            "- run: |\n"
            "    python3 scripts/ci/ort_nuget_install.py --version 1.30.0 --prefix /opt/ort"
            " && echo a\\\\\n"
            "    --not-a-helper-flag\n",
            encoding="utf-8",
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))

    def test_unreached_helper_flag_and_version_branches(self) -> None:
        workflow = Path(self.temp.name) / "helper_branches.yml"
        long_line = "a;" * (guard.MAX_STEP_LINES + 2) + " # trailing"
        self.assertEqual(guard._strip_workflow_comment(long_line), long_line)

        extra_flags = (
            "--package cpu --version 1.30.0 --prefix /a --pkgconfig-dir /b"
            " --cache-dir /c --print-pin 1.30.0 --extra /d"
        )
        cases = (
            (
                f"- run: python3 scripts/ci/ort_nuget_install.py {extra_flags}\n",
                "invalid ort_nuget_install.py arguments in step",
            ),
            (
                '- run: python3 scripts/ci/ort_nuget_install.py --version 1.30.0 --prefix "/opt/${ORT_VERSION}"\n',
                "invalid ort_nuget_install.py arguments in step",
            ),
            (
                "- run: python3 scripts/ci/ort_nuget_install.py --package cpu/gpu --version 1.30.0\n",
                "invalid ort_nuget_install.py arguments in step",
            ),
            (
                "- run: python3 scripts/ci/ort_nuget_install.py --prefix /opt/ort\n",
                "missing ORT_VERSION in step calling ort_nuget_install.py",
            ),
            (
                "- run: python3 scripts/ci/ort_nuget_install.py --package npu --version 1.30.0 --prefix /opt/ort\n",
                "unknown ONNX Runtime package 'npu' in step",
            ),
        )
        for line, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(line=line):
                workflow.write_text(line, encoding="utf-8")
                self.assertEqual(
                    guard.check_tarball_pins(files=[workflow]),
                    (1, [f"{workflow}:1: {expected}"]),
                )

    def test_cross_site_digest_conflict_and_scan_oserror(self) -> None:
        tmp_path = Path(self.temp.name)
        first = tmp_path / "Containerfile.first"
        second = tmp_path / "Containerfile.second"
        template = (
            "ARG CLANGBUILDANALYZER_SHA256={sha}\n"
            "RUN curl https://github.com/aras-p/ClangBuildAnalyzer/archive/v1.6.0.tar.gz \\\n"
            "    && sha256sum --check /tmp/cba.sha256 \\\n"
            "    && tar -xzf /tmp/cba.tar.gz\n"
        )
        first.write_text(template.format(sha="a" * 64), encoding="utf-8")
        second.write_text(template.format(sha="a" * 64), encoding="utf-8")
        self.assertEqual(guard.check_tarball_pins(files=[first, second]), (0, []))

        second.write_text(template.format(sha="b" * 64), encoding="utf-8")
        rc, findings = guard.check_tarball_pins(files=[first, second])
        self.assertEqual(rc, 1)
        self.assertEqual(len(findings), 1)
        self.assertIn("conflicting sha256 for (default, 1.6.0)", findings[0])

        rc_err, err_findings = guard.check_tarball_pins(files=[tmp_path / "missing.yml"])
        self.assertEqual(rc_err, guard.EXIT_ERROR)
        self.assertIn("Cannot read", err_findings[0])

    def test_workflow_continued_comment_and_rebind_boundaries(self) -> None:
        """Refuse continued-line comments before markers and rebinds behind unprovable `#`."""
        workflow = Path(self.temp.name) / "continued_and_rebind.yml"
        helper_ref = (
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/ort\n"
        )
        env_head = '- name: install\n  env:\n    ORT_VERSION: "1.29.0"\n  run: |\n'
        failure_cases = (
            (
                "- run: |\n    echo a \\\n      b # c \\\n"
                "    python3 scripts/ci/ort_nuget_install.py --version 9.9 --prefix /opt/ort\n",
                [f"{workflow}:2: comment boundary before ONNX Runtime marker not provable"],
            ),
            (
                "- run: |\n    echo a \\\n      b # c \\\n"
                "    curl -fsSL https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/1.99.0/x.nupkg\n",
                [f"{workflow}:2: comment boundary before ONNX Runtime marker not provable"],
            ),
            (
                env_head + "    echo $'a\\' #b'; ORT_VERSION=1.99.0\n" + helper_ref,
                [f"{workflow}:5: {guard.SHELL_LINE_FINDING}"],
            ),
            (
                env_head + "    echo ${FOO:-'} #b'}; ORT_VERSION=1.99.0\n" + helper_ref,
                [f"{workflow}:5: {guard.SHELL_LINE_FINDING}"],
            ),
            (
                "- name: dl\n  env:\n    PKG: other\n  run: |\n"
                "    echo $'a\\' #b'; PKG=microsoft.ml.onnxruntime\n"
                "    curl https://api.nuget.org/v3-flatcontainer/${PKG}/1.99.0/file\n",
                [f"{workflow}:5: {guard.SHELL_LINE_FINDING}"],
            ),
            (
                '- name: install\n  env:\n    ORT_VERSION: "1.29.0"\n  run:\n'
                "    echo $'a\\' #b'; ORT_VERSION=1.99.0;\n" + helper_ref,
                [f"{workflow}:6: {guard.YAML_PARSE_FINDING}"],
            ),
            (
                env_head + "    echo $'a\\' #b'; ORT_\\\n    VERSION=1.99.0\n" + helper_ref,
                [f"{workflow}:5: {guard.SHELL_LINE_FINDING}"],
            ),
        )
        for text, expected in failure_cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (1, expected))

        clean_cases = (
            env_head + "    true  # ORT_VERSION comes from env\n" + helper_ref,
            env_head + "    echo a # c \\\n" + helper_ref,
        )
        for text in clean_cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))

    def test_workflow_f1_multiline_quotes_and_heredoc_refused(self) -> None:
        """Refuse open quotes spanning lines, multiline quote rebinds, and heredocs."""
        workflow = Path(self.temp.name) / "f1_and_heredoc.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.29.0": {}}}}
        call_lit = "python3 scripts/ci/ort_nuget_install.py --version 9.9 --prefix /opt/ort"
        call_ref = (
            'python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" --prefix /opt/ort'
        )
        cases = (
            (
                f"- run: |\n    echo 'a\n    b # c'; {call_lit}\n",
                [f"{workflow}:2: {guard.SHELL_LINE_FINDING}"],
            ),
            (
                f"- run: |\n    echo 'a\n    # c'; {call_lit}\n",
                [f"{workflow}:2: {guard.SHELL_LINE_FINDING}"],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run: |\n'
                f"    echo 'a\n    b # c'; ORT_VERSION=1.99.0\n    {call_ref}\n",
                [f"{workflow}:4: {guard.SHELL_LINE_FINDING}"],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run: |\n'
                f"    cat <<EOF > x.sh\n    true\n    EOF\n    {call_ref}\n",
                [f"{workflow}:4: {guard.SHELL_LINE_FINDING}"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_f2_non_literal_run_scalars_refused(self) -> None:
        """Refuse quoted and folded `run` scalars on ONNX Runtime steps."""
        workflow = Path(self.temp.name) / "f2_styles.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.29.0": {}, "1.30.0": {}}}}
        call_ref = (
            "python3 scripts/ci/ort_nuget_install.py --version ${ORT_VERSION} --prefix /opt/ort"
        )
        cases = (
            (
                "- run: >-\n"
                "    python3 scripts/ci/ort_nuget_install.py\n"
                "    --version 1.30.0 --prefix /opt/ort\n",
                [
                    f"{workflow}:1: run scalar style not allowed for ONNX Runtime step"
                    " (use run: | or a one-line run:)"
                ],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run: "\n'
                f'    ORT_\\\\\n    VERSION=1.99.0;\n    {call_ref}\n    "\n',
                [f"{workflow}:3: {guard.RUN_STYLE_FINDING}"],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run: "\n'
                f'    ORT_\\\\\n\n    VERSION=1.99.0;\n    {call_ref}\n    "\n',
                [f"{workflow}:3: {guard.RUN_STYLE_FINDING}"],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run: >\n'
                f"    ORT_\\\n\n    VERSION=1.99.0;\n    {call_ref}\n",
                [f"{workflow}:3: {guard.RUN_STYLE_FINDING}"],
            ),
            (
                "- run: >\n"
                "    python3 scripts/ci/ort_nuget_\\\n\n"
                "    install.py --version 9.9 --prefix /opt/ort\n",
                [f"{workflow}:1: {guard.RUN_STYLE_FINDING}"],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run:\n'
                f"    ORT_VERSION=1.99.0;\n    {call_ref}\n",
                [f"{workflow}:3: {guard.RUN_STYLE_FINDING}"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_f3a_open_quote_env_spoof_refused(self) -> None:
        """Refuse `- env:` spoof wrapped in multiline `: '...'` inside `run: |`."""
        workflow = Path(self.temp.name) / "f3a.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        workflow.write_text(
            "- run: |\n"
            "    ORT_VERSION=1.99.0\n"
            "    : '\n"
            "    - env:\n"
            '        ORT_VERSION: "1.30.0"\n'
            "    '\n"
            '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/ort\n",
            encoding="utf-8",
        )
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:3: {guard.SHELL_LINE_FINDING}"],
        )

    def test_workflow_f3a2_closed_env_spoof_in_run_refused(self) -> None:
        """Refuse closed-line `- env:` spoofs inside `run: |` via YAML step spans."""
        workflow = Path(self.temp.name) / "f3a2.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        call = (
            'python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" --prefix /opt/ort'
        )
        cases = (
            (
                "- run: |\n    ORT_VERSION=1.99.0\n    - env:\n"
                f'        ORT_VERSION: "1.30.0"\n    {call}\n',
                [f"{workflow}:5: ambiguous ORT_VERSION in step"],
            ),
            (
                "- run: |\n    ORT_VERSION=1.99.0\n    - env:\n"
                f'        ORT_VERSION: "1.30.0"\n      run: |\n        {call}\n',
                [f"{workflow}:6: ambiguous ORT_VERSION in step"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_f3b_bare_dash_step_isolation(self) -> None:
        """Keep a bare-`-` step isolated from a preceding step's `env:` binding."""
        workflow = Path(self.temp.name) / "f3b.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        workflow.write_text(
            "jobs:\n  t:\n    steps:\n"
            '      - name: s1\n        env:\n          ORT_VERSION: "1.30.0"\n'
            "        run: echo ok\n"
            "      -\n        name: s2\n        run: |\n"
            '          python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
            " --prefix /opt/ort\n",
            encoding="utf-8",
        )
        self.assertEqual(
            guard.scan_file(workflow, packages)[0],
            [f"{workflow}:11: missing ORT_VERSION in step calling ort_nuget_install.py"],
        )

    def test_workflow_split_ort_markers_refused(self) -> None:
        """Refuse ONNX Runtime markers split across shell quoting or expansions."""
        workflow = Path(self.temp.name) / "split_markers.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.29.0": {}}}}
        cases = (
            (
                "- run: |\n"
                "    python3 scripts/ci/\"ort_nuget_\"'install.py' --version 9.9 --prefix /opt/ort\n",
                [f"{workflow}:1: {guard.MARKER_SPLIT_FINDING}"],
            ),
            (
                '- env:\n    ORT_VERSION: "1.29.0"\n  run: |\n'
                "    ORT_${X}VERSION=1.99.0\n"
                '    python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}"'
                " --prefix /opt/ort\n",
                [f"{workflow}:3: {guard.MARKER_SPLIT_FINDING}"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_non_bash_shell_and_defaults_refused(self) -> None:
        """Refuse step `shell` or `defaults.run.shell` values other than `bash`."""
        workflow = Path(self.temp.name) / "shells.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.29.0": {}}}}
        call = (
            'python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" --prefix /opt/ort'
        )
        cases = (
            (
                '- name: Install ORT\n  shell: pwsh\n  env:\n    ORT_VERSION: "1.29.0"\n'
                f"  run: |\n    {call}\n",
                [f"{workflow}:5: {guard.SHELL_FINDING}"],
            ),
            (
                "defaults:\n  run:\n    shell: sh\njobs:\n  build:\n    steps:\n"
                '      - name: Install ORT\n        env:\n          ORT_VERSION: "1.29.0"\n'
                f"        run: |\n          {call}\n",
                [f"{workflow}:10: {guard.SHELL_FINDING}"],
            ),
            (
                "jobs:\n  build:\n    defaults:\n      run:\n        shell: sh\n    steps:\n"
                '      - name: Install ORT\n        env:\n          ORT_VERSION: "1.29.0"\n'
                f"        run: |\n          {call}\n",
                [f"{workflow}:10: {guard.SHELL_FINDING}"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_unparseable_yaml_and_duplicate_env_key_refused(self) -> None:
        """Refuse malformed workflow YAML, node-bound overflow, and duplicate `env` keys."""
        workflow = Path(self.temp.name) / "yaml_errors.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.29.0": {}, "1.30.0": {}}}}
        call = (
            'python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" --prefix /opt/ort'
        )
        cases = (
            (
                "jobs:\n  build:\n    steps: [\n",
                [f"{workflow}:4: {guard.YAML_PARSE_FINDING}"],
            ),
            (
                "- []\n" * guard.MAX_YAML_NODES,
                [f"{workflow}:1: workflow YAML exceeds {guard.MAX_YAML_NODES} nodes"],
            ),
            (
                "- name: Install ORT\n  env:\n"
                '    ORT_VERSION: "1.29.0"\n    ORT_VERSION: "1.30.0"\n'
                f"  run: |\n    {call}\n",
                [f"{workflow}:6: ambiguous ORT_VERSION in step"],
            ),
            (
                '- name: Install ORT\n  env:\n    ORT_VERSION: "1.29.0"\n'
                f'  env:\n    OTHER: "1"\n  run: |\n    {call}\n',
                [f"{workflow}:7: ambiguous ORT_VERSION in step"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(expected=expected):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_ort_allowlist_clean_controls(self) -> None:
        """Accept canonical ORT step shapes and non-ORT folded/multiline steps."""
        workflow = Path(self.temp.name) / "clean_controls.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.0": {}, "1.29.0": {}}}}
        controls = (
            "jobs:\n  build:\n    steps:\n"
            "      - name: Install ONNX Runtime (Linux)\n"
            "        if: matrix.dnn && startsWith(matrix.os, 'ubuntu')\n"
            '        env:\n          ORT_VERSION: "1.29.0"\n'
            "        run: |\n"
            "          set -euo pipefail\n"
            '          sudo install -d -o "$(id -u)" /opt/onnxruntime /usr/local/lib/pkgconfig\n'
            '          python3 scripts/ci/ort_nuget_install.py --version "${ORT_VERSION}" \\\n'
            "            --prefix /opt/onnxruntime\n"
            '          echo "/opt/onnxruntime/lib" | sudo tee /etc/ld.so.conf.d/onnxruntime.conf\n'
            "          sudo ldconfig\n",
            "- run: python3 scripts/ci/ort_nuget_install.py --version 1.0\n",
            "- shell: bash\n  run: python3 scripts/ci/ort_nuget_install.py --version 1.0\n",
            "- name: Non-ORT folded multiline quote\n  run: >\n    echo 'line one\n    line two'\n",
            "jobs:\n  linux:\n    steps:\n"
            "      - run: python3 scripts/ci/ort_nuget_install.py --version 1.0\n"
            "  windows:\n    defaults:\n      run:\n        shell: msys2 {0}\n"
            "    steps:\n      - run: echo ok\n",
        )
        for text in controls[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], [])

    def test_container_quoted_version_literals_and_invalid_quotes(self) -> None:
        """Accept matched-quote numeric `--version` in containers; refuse malformed quotes."""
        container = Path(self.temp.name) / "Containerfile"
        base = "RUN python3 scripts/ci/ort_nuget_install.py --package cpu "
        for ver_arg in (
            '--version "1.30.0"',
            "--version '1.30.0'",
            '--version="1.30.0"',
            "--version='1.30.0'",
        )[: guard.MAX_COMMAND_LINES]:
            with self.subTest(ver_arg=ver_arg):
                container.write_text(f"{base}{ver_arg} --prefix /usr/local\n", encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        for ver_arg in ('--version "1.99.0"', "--version '1.99.0'")[: guard.MAX_COMMAND_LINES]:
            with self.subTest(ver_arg=ver_arg):
                container.write_text(f"{base}{ver_arg} --prefix /usr/local\n", encoding="utf-8")
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:1: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
                )
        bad_args = (
            '--version "1.30""0"',
            '--version "1.30".0',
            '--version 1."30.0"',
            "--version '1.30''0'",
            """--version "'1.30.0'" """,
            """--version '"1.30.0"' """,
            """--version "1.30.0'""",
            """--version '1.30.0" """,
            '--version "1.30.0',
            '--version 1.30.0"',
            "--version '$ORT_VERSION'",
            "--version '${ORT_VERSION}'",
            '--version "${ORT_VERSION:-1.30.0}"',
        )
        for bad in bad_args[: guard.MAX_COMMAND_LINES]:
            with self.subTest(bad=bad):
                container.write_text(f"{base}{bad.strip()} --prefix /usr/local\n", encoding="utf-8")
                self.assertEqual(
                    guard.check_tarball_pins(files=[container]),
                    (1, [f"{container}:1: {SHAPE_FINDING}"]),
                )

    def test_workflow_quoted_version_literals_and_invalid_quotes(self) -> None:
        """Accept matched-quote numeric `--version` in workflows; refuse malformed quotes."""
        workflow = Path(self.temp.name) / "quoted_version.yml"
        cmd = "python3 scripts/ci/ort_nuget_install.py"
        for ver_arg in (
            '--version "1.30.0"',
            "--version '1.30.0'",
            '--version="1.30.0"',
            "--version='1.30.0'",
        )[: guard.MAX_COMMAND_LINES]:
            with self.subTest(ver_arg=ver_arg):
                workflow.write_text(
                    f"- run: |\n    {cmd} {ver_arg} --prefix /opt/ort\n", encoding="utf-8"
                )
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        for ver_arg in ('--version "1.99.0"', "--version '1.99.0'")[: guard.MAX_COMMAND_LINES]:
            with self.subTest(ver_arg=ver_arg):
                workflow.write_text(
                    f"- run: |\n    {cmd} {ver_arg} --prefix /opt/ort\n", encoding="utf-8"
                )
                self.assertEqual(
                    guard.check_tarball_pins(files=[workflow]),
                    (1, [f"{workflow}:2: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
                )
        arg_errors = (
            '--version "1.30""0"',
            '--version "1.30".0',
            '--version 1."30.0"',
            "--version '1.30''0'",
            """--version "'1.30.0'" """,
            "--version '$ORT_VERSION'",
            "--version '${ORT_VERSION}'",
        )
        for bad in arg_errors[: guard.MAX_COMMAND_LINES]:
            with self.subTest(bad=bad):
                workflow.write_text(
                    f"- run: |\n    {cmd} {bad.strip()} --prefix /opt/ort\n", encoding="utf-8"
                )
                self.assertEqual(
                    guard.check_tarball_pins(files=[workflow]),
                    (1, [f"{workflow}:2: invalid ort_nuget_install.py arguments in step"]),
                )
        unclosed_errors = (
            """--version "1.30.0'""",
            """--version '1.30.0" """,
            '--version "1.30.0',
            '--version 1.30.0"',
        )
        for bad in unclosed_errors[: guard.MAX_COMMAND_LINES]:
            with self.subTest(bad=bad):
                workflow.write_text(
                    f"- run: |\n    {cmd} {bad.strip()} --prefix /opt/ort\n", encoding="utf-8"
                )
                self.assertEqual(
                    guard.check_tarball_pins(files=[workflow]),
                    (1, [f"{workflow}:2: {guard.SHELL_LINE_FINDING}"]),
                )

    def test_nuget_package_identity_per_address(self) -> None:
        """Refuse ORT package names on any download line while allowing separate clean lines."""
        workflow = Path(self.temp.name) / "per_address.yml"
        container = Path(self.temp.name) / "Containerfile"
        other_url = "https://api.nuget.org/v3-flatcontainer/other.pkg/1.0/other.pkg.1.0.nupkg"
        ort_url = (
            "https://api.nuget.org/v3-flatcontainer/"
            "microsoft.ml.onnxruntime/1.30.0/microsoft.ml.onnxruntime.1.30.0.nupkg"
        )
        workflow.write_text(
            "- env:\n    OTHER: other.pkg\n  run: |\n"
            "    echo microsoft.ml.onnxruntime\n"
            "    curl -fsSL https://api.nuget.org/v3-flatcontainer/${OTHER}/1.0/file\n",
            encoding="utf-8",
        )
        self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        container.write_text(
            f"RUN echo microsoft.ml.onnxruntime && curl -fsSL {other_url}\n", encoding="utf-8"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: ONNX Runtime download must use helper"]),
        )
        refused_workflows = (
            (
                f"- run: echo microsoft.ml.onnxruntime && curl -fsSL {other_url}\n",
                [f"{workflow}:1: ONNX Runtime download must use helper"],
            ),
            (
                "- env:\n    OTHER: other.pkg\n  run: |\n"
                "    echo microsoft.ml.onnxruntime"
                " && curl -fsSL https://api.nuget.org/v3-flatcontainer/${OTHER}/1.0/file\n",
                [f"{workflow}:4: ONNX Runtime download must use helper"],
            ),
            (
                f"- run: echo microsoft.ml.onnxruntime && curl -fsSL {other_url} {ort_url}\n",
                [f"{workflow}:1: ONNX Runtime download must use helper"],
            ),
            (
                "- env:\n    ORT: microsoft.ml.onnxruntime\n  run: |\n"
                "    curl -fsSL https://api.nuget.org/v3-flatcontainer/${UNKNOWN}/1.0/a"
                " https://api.nuget.org/v3-flatcontainer/${ORT}/1.0/b\n",
                [f"{workflow}:4: ONNX Runtime download must use helper"],
            ),
            (
                f'- run: echo "microsoft.ml".onnxruntime && curl -fsSL {other_url}\n',
                [f"{workflow}:1: {guard.MARKER_SPLIT_FINDING}"],
            ),
        )
        for text, expected in refused_workflows[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (1, expected))

    def test_ort_package_from_non_nuget_host_refused(self) -> None:
        """Refuse direct ONNX Runtime downloads from non-NuGet hosts while allowing other files."""
        workflow = Path(self.temp.name) / "mirror.yml"
        container = Path(self.temp.name) / "Containerfile"
        step_head = "jobs:\n  build:\n    steps:\n      - run: "
        cases: tuple[tuple[Path, str, tuple[int, list[str]]], ...] = (
            (
                workflow,
                step_head
                + "curl -fsSLO https://mirror.example/microsoft.ml.onnxruntime.1.30.0.nupkg\n",
                (1, [f"{workflow}:4: ONNX Runtime download must use helper"]),
            ),
            (
                container,
                "FROM ubuntu:24.04\n"
                "RUN curl -fsSLO https://mirror.example/microsoft.ml.onnxruntime.1.30.0.nupkg\n",
                (1, [f"{container}:2: ONNX Runtime download must use helper"]),
            ),
            (
                workflow,
                step_head
                + 'curl -fsSLO "https://mirror.example/microsoft.ml.onnxruntime.1.30.0.nupkg"\n',
                (1, [f"{workflow}:4: ONNX Runtime download must use helper"]),
            ),
            (
                workflow,
                step_head + "curl -fsSLO https://mirror.example/other.pkg.1.0.nupkg\n",
                (0, []),
            ),
        )
        for target, text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(target=target.name, text=text):
                target.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[target]), expected)

    def test_workflow_continuation_indentation_and_token_gluing(self) -> None:
        """Preserve deeper continuation indentation in `run: |` while keeping base-indent gluing."""
        workflow = Path(self.temp.name) / "continuation_indent.yml"
        clean_cases = (
            "jobs:\n  build:\n    steps:\n      - run: |\n"
            "          python3 scripts/ci/ort_nuget_install.py --version 1.30.0\\\n"
            "            --prefix /opt/ort\n",
            "jobs:\n  build:\n    steps:\n      - run: |\n"
            "          python3 scripts/ci/ort_nuget_install.py --version 1.3\\\n"
            "          0.0 --prefix /opt/ort\n",
        )
        for text in clean_cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), (0, []))
        workflow.write_text(
            "jobs:\n  build:\n    steps:\n      - run: |\n"
            "          python3 scripts/ci/ort_nuget_install.py --version 1.9\\\n"
            "          9.0 --prefix /opt/ort\n",
            encoding="utf-8",
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[workflow]),
            (1, [f"{workflow}:5: unpinned ORT_VERSION '1.99.0' for package 'cpu'"]),
        )

    def test_container_nuget_address_counting_and_dedup(self) -> None:
        """Count NuGet addresses per candidate and deduplicate continued container findings."""
        container = Path(self.temp.name) / "Containerfile"
        unit = " https://api.nuget.org/v3-flatcontainer/other.pkg/1.0/file"
        clean_cases = (
            "RUN curl" + unit * 129 + "\n",
            "RUN curl" + unit * guard.MAX_COMMAND_LINES + "\n",
            "RUN curl" + unit * 65 + " \\\n    " + unit.lstrip() + unit * 63 + "\n",
            "RUN curl" + unit * 128 + " \\\n    " + unit.lstrip() + unit * 127 + "\n",
        )
        for count_idx, text in enumerate(clean_cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=count_idx):
                container.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[container]), (0, []))
        container.write_text(
            "RUN curl" + unit * (guard.MAX_COMMAND_LINES + 1) + "\n", encoding="utf-8"
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: NuGet address limit exceeded"]),
        )
        container.write_text(
            "RUN curl https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/1.0/a \\\n"
            "    && echo done\n",
            encoding="utf-8",
        )
        self.assertEqual(
            guard.check_tarball_pins(files=[container]),
            (1, [f"{container}:1: ONNX Runtime download must use helper"]),
        )

    def test_workflow_duplicate_run_key_refused(self) -> None:
        """Refuse ORT workflow steps that define duplicate `run:` keys."""
        workflow = Path(self.temp.name) / "dup_run.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        call = "python3 scripts/ci/ort_nuget_install.py --version 1.30.0 --prefix /opt/ort"
        cases = (
            (
                f"- name: Install ORT\n  run: {call}\n  run: echo second\n",
                [f"{workflow}:2: {guard.RUN_STYLE_FINDING}"],
            ),
            (
                f"- name: Install ORT\n  run: echo first\n  run: |\n    {call}\n",
                [f"{workflow}:3: {guard.RUN_STYLE_FINDING}"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_effective_shell_precedence(self) -> None:
        """Take the step shell, then the job default, then the workflow default; refuse sh and repeats."""
        workflow = Path(self.temp.name) / "effective_shell.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.29.0": {}}}}
        top_sh = "defaults:\n  run:\n    shell: sh\n"
        top_bash = "defaults:\n  run:\n    shell: bash\n"
        job_sh = "    defaults:\n      run:\n        shell: sh\n"
        job_bash = "    defaults:\n      run:\n        shell: bash\n"
        job_dir = "    defaults:\n      run:\n        working-directory: ci\n"
        job_dup = "    defaults:\n      run:\n        shell: bash\n        shell: bash\n"
        cases = (
            ("", "", "", True),
            (top_sh, job_bash, "", True),
            (top_sh, "", "bash", True),
            (top_bash, job_sh, "bash", True),
            (top_bash, job_sh, "", False),
            (top_sh, job_dir, "", False),
            (top_bash, job_bash, "sh", False),
            (top_sh, job_dup, "bash", False),
            (top_bash + top_bash, "", "", False),
        )
        for label, (top, job, step_shell, passes) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                text = _shell_workflow(top, job, step_shell)
                workflow.write_text(text, encoding="utf-8")
                run_line = text[: text.index("        run: |")].count("\n") + 1
                expected = [] if passes else [f"{workflow}:{run_line}: {guard.SHELL_FINDING}"]
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_workflow_duplicate_shell_key_refused(self) -> None:
        """Refuse ORT workflow steps that define duplicate `shell:` keys."""
        workflow = Path(self.temp.name) / "dup_shell.yml"
        packages: dict[str, dict[str, Any]] = {"cpu": {"versions": {"1.30.0": {}}}}
        call = "python3 scripts/ci/ort_nuget_install.py --version 1.30.0 --prefix /opt/ort"
        cases = (
            (
                f"- name: Install ORT\n  shell: bash\n  shell: sh\n  run: |\n    {call}\n",
                [f"{workflow}:4: {guard.SHELL_FINDING}"],
            ),
            (
                f"- name: Install ORT\n  shell: bash\n  shell: bash\n  run: |\n    {call}\n",
                [f"{workflow}:4: {guard.SHELL_FINDING}"],
            ),
        )
        for text, expected in cases[: guard.MAX_COMMAND_LINES]:
            with self.subTest(text=text):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.scan_file(workflow, packages)[0], expected)

    def test_nuget_and_ort_address_bypasses_refused(self) -> None:
        """Refuse mixed NuGet/mirror ORT lines, dot segments, and percent-encoded markers."""
        workflow = Path(self.temp.name) / "addr_bypasses.yml"
        head = "jobs:\n  build:\n    steps:\n      - run: "
        nuget = "https://api.nuget.org/v3-flatcontainer/"
        dl_msg = "ONNX Runtime download must use helper"
        unres_msg = "NuGet download with unresolved package"
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            (
                f"{head}curl -fsSLO {nuget}other.pkg/1.0/a.nupkg"
                " https://mirror.example/microsoft.ml.onnxruntime.1.99.0.nupkg\n",
                (1, [f"{workflow}:4: {dl_msg}"]),
            ),
            (
                f"{head}curl -fsSLO {nuget}./microsoft.ml.onnxruntime/1.99.0/ort.nupkg\n",
                (1, [f"{workflow}:4: {dl_msg}"]),
            ),
            (
                f"{head}curl -fsSLO {nuget}./other.pkg/1.0/a.nupkg\n",
                (1, [f"{workflow}:4: {unres_msg}"]),
            ),
            (
                f"{head}curl -fsSLO {nuget}other.pkg/../other.pkg/1.0/a.nupkg\n",
                (1, [f"{workflow}:4: {unres_msg}"]),
            ),
            (
                f"{head}curl -fsSLO {nuget}-bad.pkg-/1.0/a.nupkg\n",
                (1, [f"{workflow}:4: {unres_msg}"]),
            ),
            (
                f'- env:\n    PKG: "."\n  run: |\n    curl -fsSLO {nuget}${{PKG}}/other/1.0/a\n',
                (1, [f"{workflow}:4: {unres_msg}"]),
            ),
            (
                f"{head}curl -fsSLO https://mirror.example/microsoft.ml.%6fnnxruntime.1.99.0.nupkg\n",
                (1, [f"{workflow}:4: {dl_msg}"]),
            ),
            (
                f"{head}curl -fsSLO https://mirror.example/microsoft.ml.%256fnnxruntime.1.99.0.nupkg\n",
                (1, [f"{workflow}:4: {dl_msg}"]),
            ),
            (f"{head}curl -fsSLO https://example.com/cpython-3.13.16%2B20261001.tar.gz\n", (0, [])),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)

    def test_percent_decode_round_boundaries(self) -> None:
        """Accept percent-encoding settling in <=3 rounds and refuse encoded markers or round 4."""
        workflow = Path(self.temp.name) / "decode_bounds.yml"
        container = Path(self.temp.name) / "Containerfile"
        head = "jobs:\n  build:\n    steps:\n      - run: "
        cases: tuple[tuple[Path, str, tuple[int, list[str]]], ...] = (
            (
                workflow,
                f"{head}curl -fsSLO https://example.com/cpython-3.13%25252B2026.tar.gz\n",
                (0, []),
            ),
            (
                workflow,
                f"{head}curl -fsSLO https://mirror.example/microsoft.ml.%25256fnnxruntime.1.99.0.nupkg\n",
                (1, [f"{workflow}:4: ONNX Runtime download must use helper"]),
            ),
            (
                workflow,
                f"{head}curl -fsSLO https://example.com/cpython-3.13%2525252B2026.tar.gz\n",
                (1, [f"{workflow}:4: {guard.PERCENT_ENCODING_FINDING}"]),
            ),
            (
                container,
                "FROM ubuntu:24.04\n"
                "RUN curl -fsSLO https://example.com/cpython-3.13%2525252B2026.tar.gz\n",
                (1, [f"{container}:2: {guard.PERCENT_ENCODING_FINDING}"]),
            ),
            (
                workflow,
                "- run: |\n"
                "    echo 'x' # https://mirror.example/microsoft.ml.%6fnnxruntime.1.99.0.nupkg\n",
                (1, [f"{workflow}:2: {guard.COMMENT_BOUNDARY_FINDING}"]),
            ),
            (
                workflow,
                "- run: >-\n    curl https://mirror.example/microsoft.ml.%6fnnxruntime.1.99.0.nupkg\n",
                (1, [f"{workflow}:1: {guard.RUN_STYLE_FINDING}"]),
            ),
            (
                workflow,
                f"{head}curl https://github.com/microsoft/onnxruntime/releases/%64ownload/v1/a.tgz\n",
                (1, [f"{workflow}:4: old ONNX Runtime release source forbidden"]),
            ),
        )
        for label, (target, text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label, target=target.name):
                target.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[target]), expected)

    def test_workflow_yaml_anchors_aliases_and_merge_keys_refused(self) -> None:
        """Refuse YAML anchors, aliases, merge keys, and shifted `run` scalars on ORT files."""
        workflow = Path(self.temp.name) / "yaml_aliases.yml"
        helper = "python3 scripts/ci/ort_nuget_install.py"
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            (
                "jobs:\n  build:\n    steps:\n"
                '      - env: {ORT_VERSION: "1.30.0"}\n'
                "        run: &r |\n"
                f'          {helper} --version "$ORT_VERSION" --prefix /opt/ort\n'
                '      - env: {ORT_VERSION: "1.99.0"}\n'
                "        run: *r\n",
                (1, [f"{workflow}:5: {guard.YAML_ANCHOR_FINDING}"]),
            ),
            (
                "x: &s\n"
                "  run: >-\n"
                "    python3 scripts/ci/ort_nuget_\n"
                "    install.py --version 9.9\n"
                "jobs:\n  build:\n    steps:\n      - <<: *s\n",
                (1, [f"{workflow}:1: {guard.YAML_ANCHOR_FINDING}"]),
            ),
            (
                "jobs:\n  build:\n    steps:\n"
                f"      - <<: {{run: {helper} --version 9.9 --prefix /opt/ort}}\n",
                (1, [f"{workflow}:4: {guard.YAML_ANCHOR_FINDING}"]),
            ),
            (
                f"- run:\n    {helper} --version 1.30.0 --prefix /opt/ort\n",
                (1, [f"{workflow}:1: {guard.RUN_STYLE_FINDING}"]),
            ),
            (
                "x: &s\n  run: echo ok\njobs:\n  build:\n    steps:\n      - <<: *s\n",
                (0, []),
            ),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)

    def test_workflow_yaml_node_cap_boundary(self) -> None:
        """Accept workflows of MAX_YAML_NODES - 1 nodes and refuse one node past the cap."""
        workflow = Path(self.temp.name) / "node_cap.yml"
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            ("- []\n" * (guard.MAX_YAML_NODES - 2), (0, [])),
            ("- a\n" * (guard.MAX_YAML_NODES - 2), (0, [])),
            (
                "- []\n" * (guard.MAX_YAML_NODES - 1),
                (1, [f"{workflow}:1: workflow YAML exceeds {guard.MAX_YAML_NODES} nodes"]),
            ),
            (
                "- a\n" * (guard.MAX_YAML_NODES - 1),
                (1, [f"{workflow}:1: workflow YAML exceeds {guard.MAX_YAML_NODES} nodes"]),
            ),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label, lines=text.count("\n")):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)

    def test_workflow_yaml_depth_cap_boundary(self) -> None:
        """Accept nesting of exactly MAX_YAML_DEPTH levels; refuse deeper nesting before compose."""
        workflow = Path(self.temp.name) / "depth_cap.yml"
        inner = guard.MAX_YAML_DEPTH - 1
        refused = (1, [f"{workflow}:1: {guard.YAML_DEPTH_FINDING}"])
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            ("x: " + "[" * inner + "]" * inner + "\n", (0, [])),
            ("x: " + "[" * (inner + 1) + "]" * (inner + 1) + "\n", refused),
            ("x: " + "[" * 1200 + "]" * 1200 + "\n", refused),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)

    def test_compose_recursion_limit_becomes_depth_finding(self) -> None:
        """The compose step turns RecursionError into the depth finding (second barrier)."""
        deep = "x: " + "[" * 1200 + "]" * 1200 + "\n"
        self.assertEqual(guard._compose_workflow(deep), (None, 1, guard.YAML_DEPTH_FINDING))
        root, line, finding = guard._compose_workflow("x: [[1]]\n")
        self.assertEqual((line, finding), (None, ""))
        self.assertIsInstance(root, yaml.MappingNode)

    def test_workflow_flow_steps_and_nested_reparse_refused(self) -> None:
        """Refuse flow-style ORT steps and multi-step slices during binding resolution."""
        workflow = Path(self.temp.name) / "flow_steps.yml"
        call = 'python3 scripts/ci/ort_nuget_install.py --version "$ORT_VERSION" --prefix /opt/ort'
        job_head = 'jobs:\n  build:\n    env:\n      ORT_VERSION: "1.99.0"\n'
        cases: tuple[tuple[str, tuple[int, list[str]]], ...] = (
            (
                f"{job_head}"
                '    steps: [ { env: { ORT_VERSION: "1.30.0" }, run: echo ok }, {\n'
                f"      run: {call}\n"
                "    } ]\n",
                (1, [f"{workflow}:6: {guard.FLOW_STEP_FINDING}"]),
            ),
            (
                f"{job_head}"
                "    steps:\n"
                '      - { a: [ { env: { ORT_VERSION: "1.30.0" }, run: echo ok } ],\n'
                f"          run: {call}\n"
                "        }\n",
                (1, [f"{workflow}:7: {guard.FLOW_STEP_FINDING}"]),
            ),
            (
                f"{job_head}"
                "    steps: [\n"
                '      { a: [ { env: { ORT_VERSION: "1.30.0" }, run: echo ok } ],\n'
                f"        run: {call}\n"
                "      }\n"
                "    ]\n",
                (1, [f"{workflow}:7: {guard.FLOW_STEP_FINDING}"]),
            ),
            (
                f"{job_head}"
                "    steps:\n"
                "      - a:\n"
                "          - env:\n"
                '              ORT_VERSION: "1.30.0"\n'
                "            run: echo ok\n"
                "        run: |\n"
                f"          {call}\n",
                (1, [f"{workflow}:11: ambiguous ORT_VERSION in step"]),
            ),
            ("jobs:\n  build:\n    steps: [ { run: echo ok } ]\n", (0, [])),
        )
        for label, (text, expected) in enumerate(cases[: guard.MAX_COMMAND_LINES]):
            with self.subTest(case=label):
                workflow.write_text(text, encoding="utf-8")
                self.assertEqual(guard.check_tarball_pins(files=[workflow]), expected)
