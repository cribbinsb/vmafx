# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A CI job that runs ``meson setup`` carries zimg, which the default build requires."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

REPO = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO / ".github" / "workflows"
APT_LISTS = REPO / ".github" / "apt"
MATRIX = WORKFLOWS / "libvmaf-build-matrix.yml"
ZIMG_ACTION = "./.github/actions/zimg-windows"
ACTION_MANIFEST = REPO / ".github" / "actions" / "zimg-windows" / "action.yml"
INSTALL_EXIT_LINE = "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }"
NETFLIX_FIXTURES_MANIFEST = REPO / ".github" / "actions" / "netflix-fixtures" / "action.yml"
CACHE_PIN_RE = re.compile(
    r"uses:\s+actions/cache/restore@([0-9a-f]{40}  # v[0-9]+\.[0-9]+\.[0-9]+)"
)
ZIMG_SOURCES = (
    "libzimg-dev",
    "brew install",
    "setup-zimg-windows.ps1",
    "scripts/setup/ubuntu.sh",
    "-zimg",
)
EXPECTED_WINDOWS_ACTION_JOBS: dict[tuple[str, str], tuple[str, str | None]] = {
    ("build.yml", "build-work"): ("x64-windows-static-md", "matrix.windows"),
    ("ffmpeg-integration.yml", "ffmpeg-msvc-work"): ("x64-windows-static-md", None),
    ("libvmaf-build-matrix.yml", "windows-gpu-build"): (
        "x64-windows-static-md",
        "steps.leg.outputs.run == 'true' && runner.os == 'Windows'",
    ),
    ("libvmaf-build-matrix.yml", "windows-arm64"): ("arm64-windows-static-md", None),
}
EXPECTED_DIRECT_SCRIPT_JOBS: dict[tuple[str, str], str] = {
    ("windows-tester-bundle.yml", "build"): (
        "pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet $env:ZIMG_TRIPLET"
    ),
}
MAX_WORKFLOW_BYTES = 65_536
EXPECTED_ACTION_STEP_COUNT = 4
# The image of these self-hosted runners is built from dev/Containerfile.
RUNNER_IMAGE_JOBS = {
    ("sycl-parity.yml", "sycl-parity"),
    ("tests-and-quality-gates.yml", "coverage-gpu"),
}


def step_uses_zimg_action(step: dict[str, Any]) -> bool:
    """Return True when a workflow step invokes the Windows zimg composite action with a triplet."""
    with_map = step.get("with")
    return (
        step.get("uses") == ZIMG_ACTION
        and "run" not in step
        and isinstance(with_map, dict)
        and bool(str(with_map.get("triplet", "")).strip())
    )


def step_text(step: dict[str, Any]) -> str:
    """Concatenate run, uses, and with fields for text-based zimg detection."""
    return "\n".join(str(step.get(key, "")) for key in ("run", "uses", "with"))


def apt_lists_with_zimg() -> list[str]:
    return [
        f".github/apt/{path.name}"
        for path in sorted(APT_LISTS.glob("*.txt"))
        if "libzimg-dev" in path.read_text(encoding="utf-8").splitlines()
    ]


def job_carries_zimg(text: str, lists: list[str]) -> bool:
    return any(source in text for source in (*ZIMG_SOURCES, *lists))


def job_steps_carry_zimg(steps: list[dict[str, Any]], lists: list[str]) -> bool:
    """Return True when job steps install zimg via the Windows action or a known source."""
    text = "\n".join(step_text(step) for step in steps)
    return any(step_uses_zimg_action(step) for step in steps) or job_carries_zimg(text, lists)


def jobs_without_zimg() -> list[tuple[str, str]]:
    """Return every workflow job running meson setup that lacks a declared zimg source."""
    lists = apt_lists_with_zimg()
    missing = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}
        for name, job in jobs.items():
            steps = job.get("steps") or []
            text = "\n".join(step_text(step) for step in steps)
            if "meson setup" in text and not job_steps_carry_zimg(steps, lists):
                missing.append((path.name, name))
    return missing


def apt_steps_without_zimg(steps: list[dict[str, Any]]) -> list[str]:
    return [
        str(step.get("name"))
        for step in steps
        if "apt-get -yq install" in str(step.get("run", ""))
        and "ninja-build" in str(step.get("run", ""))
        and "libzimg-dev" not in str(step.get("run", ""))
    ]


def test_every_meson_job_carries_zimg() -> None:
    assert set(jobs_without_zimg()) == RUNNER_IMAGE_JOBS


def test_the_runner_image_carries_zimg() -> None:
    text = (REPO / "dev" / "Containerfile").read_text(encoding="utf-8")
    assert "libzimg-dev" in text
    runner = (REPO / "dev" / "Containerfile.runner").read_text(encoding="utf-8")
    assert "vmaf-dev-mcp" in runner


def test_a_job_without_zimg_is_found() -> None:
    assert not job_carries_zimg("meson setup build core\nsudo apt-get install gcc", [])
    assert job_carries_zimg("grep .github/apt/x.txt", [".github/apt/x.txt"])


def test_every_matrix_install_step_carries_zimg() -> None:
    workflow = yaml.safe_load(MATRIX.read_text(encoding="utf-8"))
    assert apt_steps_without_zimg(workflow["jobs"]["libvmaf-build"]["steps"]) == []


def test_a_matrix_install_step_without_zimg_is_found() -> None:
    step = {"name": "base", "run": "sudo -E apt-get -yq install ccache ninja-build nasm gcc g++"}
    assert apt_steps_without_zimg([step]) == ["base"]


def stages(text: str) -> dict[str, str]:
    """Stage name to its own text and its base stage, in file order."""
    found: dict[str, str] = {}
    parts = re.split(r"(?m)^(?=FROM\s)", text)
    for part in parts[1:]:
        header = part.splitlines()[0].split()
        name = header[-1] if "AS" in header else f"unnamed-{len(found)}"
        inherited = found.get(header[1], "")
        code = (line for line in part.splitlines() if not line.lstrip().startswith("#"))
        found[name] = "\n".join((inherited, *code))
    return found


def ffmpeg_stages_without_zimg(text: str) -> list[str]:
    return [
        name
        for name, body in stages(text).items()
        if "--enable-libvmaf" in body and "libzimg-dev" not in body
    ]


def test_every_ffmpeg_stage_can_resolve_libvmaf() -> None:
    """FFmpeg's configure asks pkg-config for libvmaf, whose Requires names zimg."""
    for name in (
        "Dockerfile",
        "Containerfile.vmafx",
        "dev/Containerfile",
        "docker/Dockerfile.node",
    ):
        text = (REPO / name).read_text(encoding="utf-8")
        assert "--enable-libvmaf" in text, name
        assert ffmpeg_stages_without_zimg(text) == [], name


def test_an_ffmpeg_stage_without_zimg_is_found() -> None:
    text = "FROM a AS deps\nRUN apt-get install gcc\nFROM deps AS ff\nRUN ./configure --enable-libvmaf\n"
    assert ffmpeg_stages_without_zimg(text) == ["ff"]
    fixed = text.replace("gcc", "libzimg-dev")
    assert ffmpeg_stages_without_zimg(fixed) == []


def test_only_the_no_zimg_leg_expects_the_refusal() -> None:
    workflow = yaml.safe_load(MATRIX.read_text(encoding="utf-8"))
    job = next(
        job
        for job in workflow["jobs"].values()
        if any(step.get("name") == "Run tox tests (ubuntu)" for step in job.get("steps", []))
    )
    step = next(step for step in job["steps"] if step.get("name") == "Run tox tests (ubuntu)")
    assert (
        step["env"]["VMAF_EXPECT_NO_ZIMG"]
        == "${{ format('{0}', matrix.zimg) == 'false' && '1' || '' }}"
    )
    legs = job["strategy"]["matrix"]["include"]
    assert [leg["name"] for leg in legs if leg.get("zimg") is False] == ["Ubuntu gcc no zimg"]
    assert all(
        "enable_zimg=false" not in str(leg.get("meson_extra", ""))
        for leg in legs
        if leg.get("zimg") is not False
    )


def windows_zimg_wiring(
    workflows: dict[str, dict[str, Any]],
) -> tuple[dict[tuple[str, str], tuple[str, str | None]], dict[tuple[str, str], str]]:
    """Collect Windows zimg composite-action callers and direct setup-script callers."""
    action_calls: dict[tuple[str, str], tuple[str, str | None]] = {}
    direct_calls: dict[tuple[str, str], str] = {}
    for filename, doc in sorted(workflows.items()):
        for job_id, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if step.get("uses") == ZIMG_ACTION:
                    with_map = step.get("with") or {}
                    triplet = str(with_map.get("triplet", ""))
                    condition = step.get("if")
                    action_calls[(filename, job_id)] = (
                        triplet,
                        None if condition is None else str(condition),
                    )
                run_text = str(step.get("run", "")).strip()
                if "setup-zimg-windows.ps1" in run_text:
                    direct_calls[(filename, job_id)] = run_text
    return action_calls, direct_calls


def _loaded_workflows() -> dict[str, dict[str, Any]]:
    """Load every workflow YAML mapping under .github/workflows."""
    return {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted(WORKFLOWS.glob("*.yml"))
    }


def test_zimg_action_step_requires_non_empty_triplet() -> None:
    """Refuse bare mentions or triplet-less uses of the Windows zimg composite action."""
    meson_step = {"run": "meson setup build core"}
    assert not job_steps_carry_zimg([meson_step, {"run": "echo zimg-windows"}], [])
    assert not job_steps_carry_zimg([meson_step, {"uses": ZIMG_ACTION}], [])
    assert not job_steps_carry_zimg(
        [meson_step, {"uses": ZIMG_ACTION, "with": {"triplet": ""}}], []
    )
    valid = {"uses": ZIMG_ACTION, "with": {"triplet": "x64-windows-static-md"}}
    assert job_steps_carry_zimg([meson_step, valid], [])


def test_four_windows_ci_jobs_use_zimg_action_and_tester_bundle_stays_uncached() -> None:
    """The four Windows CI jobs use zimg-windows with exact triplets and ifs; bundle stays direct."""
    workflows = _loaded_workflows()
    action_calls, direct_calls = windows_zimg_wiring(workflows)
    assert action_calls == EXPECTED_WINDOWS_ACTION_JOBS
    assert direct_calls == EXPECTED_DIRECT_SCRIPT_JOBS
    bundle_script = direct_calls[("windows-tester-bundle.yml", "build")]
    assert "-CacheRoot" not in bundle_script
    bundle_text = (WORKFLOWS / "windows-tester-bundle.yml").read_text(encoding="utf-8")
    assert "actions/cache" not in bundle_text

    planted = copy.deepcopy(workflows)
    planted["windows-tester-bundle.yml"]["jobs"]["build"]["steps"].append(
        {"run": "pwsh -File scripts/ci/setup-zimg-windows.ps1 -Triplet x -CacheRoot c"}
    )
    _, planted_direct = windows_zimg_wiring(planted)
    assert "-CacheRoot" in planted_direct[("windows-tester-bundle.yml", "build")]


def test_all_workflows_stay_below_the_github_byte_limit() -> None:
    """Every workflow file under .github/workflows stays strictly within 65536 bytes."""
    oversized = {
        path.name: path.stat().st_size
        for path in sorted(WORKFLOWS.glob("*.yml"))
        if path.stat().st_size >= MAX_WORKFLOW_BYTES
    }
    assert oversized == {}


def _expected_cache_pin() -> str:
    """Read the pinned actions/cache version and comment from netflix-fixtures/action.yml."""
    match = CACHE_PIN_RE.search(NETFLIX_FIXTURES_MANIFEST.read_text(encoding="utf-8"))
    assert match is not None
    return match.group(1)


def _pwsh_script_step_problems(
    step: dict[str, Any], label: str, required_flag: str, *, require_output: bool = False
) -> list[str]:
    """Validate one pwsh composite-action step invoking setup-zimg-windows.ps1."""
    problems: list[str] = []
    if step.get("shell") != "pwsh" or not str(step.get("id", "")):
        problems.append(f"{label} step needs id and shell: pwsh")
    run_text = str(step.get("run", ""))
    has_script = "pwsh -File scripts/ci/setup-zimg-windows.ps1" in run_text
    if not has_script or required_flag not in run_text:
        problems.append(
            f"{label} step must run setup-zimg-windows.ps1 {required_flag} via pwsh -File"
        )
    if require_output and "GITHUB_OUTPUT" not in run_text:
        problems.append(f"{label} step must write key to GITHUB_OUTPUT")
    return problems


def _cache_step_problems(
    restore_step: dict[str, Any],
    save_step: dict[str, Any],
    install_id: str,
    expected_with: dict[str, str],
    pin_sha: str,
) -> list[str]:
    """Validate the restore and miss-only save steps of zimg-windows/action.yml."""
    problems: list[str] = []
    restore_id = str(restore_step.get("id", ""))
    if restore_step.get("uses") != f"actions/cache/restore@{pin_sha}" or not restore_id:
        problems.append("restore step must use pinned actions/cache/restore with an id")
    if restore_step.get("with") != expected_with:
        problems.append(
            "restore step must target runner.temp/vcpkg-cache with script key and no restore-keys"
        )
    save_matches = (
        save_step.get("uses") == f"actions/cache/save@{pin_sha}"
        and save_step.get("with") == expected_with
    )
    if not save_matches:
        problems.append(
            "save step must use pinned actions/cache/save with runner.temp/vcpkg-cache and script key"
        )
    save_if = str(save_step.get("if", ""))
    miss_guard = f"steps.{restore_id}.outputs.cache-hit != 'true'"
    success_guard = f"steps.{install_id}.outcome == 'success'"
    if miss_guard not in save_if or success_guard not in save_if or "always()" in save_if:
        problems.append("save step must run only on a restore miss when the install step succeeded")
    return problems


def _swallowed_failure_problems(
    steps: list[dict[str, Any]], install_step: dict[str, Any]
) -> list[str]:
    """Report a failed install that the action would count as a success."""
    problems = [
        f"step {step.get('name')!r} must not set continue-on-error"
        for step in steps
        if "continue-on-error" in step
    ]
    run_lines = [line.strip() for line in str(install_step.get("run", "")).splitlines()]
    if not run_lines or run_lines[-1] != INSTALL_EXIT_LINE:
        problems.append(f"install step must end with {INSTALL_EXIT_LINE!r}")
    return problems


def _action_step_problems(steps: list[dict[str, Any]], pin_sha: str) -> list[str]:
    """Validate the key, restore, install, and save steps of zimg-windows/action.yml."""
    if len(steps) != EXPECTED_ACTION_STEP_COUNT:
        return [
            f"expected {EXPECTED_ACTION_STEP_COUNT} steps (key, restore, install, save), "
            f"found {len(steps)}"
        ]
    key_step, restore_step, install_step, save_step = steps
    key_id = str(key_step.get("id", ""))
    install_id = str(install_step.get("id", ""))
    expected_cache_with = {
        "path": "${{ runner.temp }}/vcpkg-cache",
        "key": f"${{{{ steps.{key_id}.outputs.key }}}}",
    }
    return [
        *_pwsh_script_step_problems(key_step, "key", "-PrintCacheKey", require_output=True),
        *_pwsh_script_step_problems(install_step, "install", "-CacheRoot"),
        *_swallowed_failure_problems(steps, install_step),
        *_cache_step_problems(restore_step, save_step, install_id, expected_cache_with, pin_sha),
    ]


def zimg_action_problems(raw_text: str, pin: str) -> list[str]:
    """Return contract violations in raw YAML text of .github/actions/zimg-windows/action.yml."""
    manifest = yaml.safe_load(raw_text)
    if not isinstance(manifest, dict):
        return ["manifest is not a mapping"]
    problems: list[str] = []
    triplet_input = ((manifest.get("inputs") or {}).get("triplet")) or {}
    if triplet_input.get("required") is not True:
        problems.append("triplet input must be required: true")
    for subaction in ("restore", "save"):
        if f"uses: actions/cache/{subaction}@{pin}\n" not in raw_text:
            problems.append(f"actions/cache/{subaction} must carry exact pin and comment {pin!r}")
    runs = manifest.get("runs") or {}
    if runs.get("using") != "composite" or not isinstance(runs.get("steps"), list):
        return [*problems, "runs.using must be composite with a steps list"]
    problems.extend(_action_step_problems(runs["steps"], pin.split(maxsplit=1)[0]))
    return problems


def test_zimg_windows_composite_action_saves_only_on_miss_with_script_key() -> None:
    """Verify zimg-windows/action.yml key, restore, script, and miss-only save contract."""
    pin = _expected_cache_pin()
    raw = ACTION_MANIFEST.read_text(encoding="utf-8")
    assert zimg_action_problems(raw, pin) == []
    for label, broken in (
        ("unconditional-save", raw.replace("!= 'true'", "== 'true'")),
        ("save-on-failure", raw.replace("outcome == 'success'", "outcome != 'skipped'")),
        ("always-save", raw.replace("if: ", "if: always() && ")),
        ("hardcoded-key", raw.replace("-PrintCacheKey", "-Triplet x")),
        ("swallowed-exit", raw.replace("{ exit $LASTEXITCODE }", "{ exit 0 }")),
        ("dropped-exit", raw.replace(INSTALL_EXIT_LINE, "")),
        (
            "ignored-install-failure",
            raw.replace("id: install\n", "id: install\n      continue-on-error: true\n"),
        ),
        (
            "restore-keys",
            raw.replace(
                "path: ${{ runner.temp }}/vcpkg-cache\n",
                "path: ${{ runner.temp }}/vcpkg-cache\n        restore-keys: vmaf-zimg-\n",
                1,
            ),
        ),
    ):
        assert broken != raw, label
        assert zimg_action_problems(broken, pin) != [], label
