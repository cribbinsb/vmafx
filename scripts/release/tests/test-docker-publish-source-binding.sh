#!/usr/bin/env bash
# Regression test for release-tag/source binding in production image workflows.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../../.." && pwd)"

python3 - "$REPO_ROOT" <<'PY'
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
# Job names carry the SDK generation ("build-rocm7" -> "build-rocm10",
# "build-oneapi2025" -> "build-oneapi2026"), so they change every time a vendor
# SDK is bumped. Matching the exact name made this test fail on the rename
# rather than on anything it is actually checking. Match the stable prefix and
# resolve the real job name from the workflow instead; the assertion that
# matters is that exactly one such build job exists and is source-bound.
workflows = {
    ".github/workflows/docker-publish-production.yml": (
        "build-cpu",
        "build-cuda",
        "build-rocm",
        "build-oneapi",
        "build-server",
    ),
    # The multi-platform images are built by the reusable workflow below.
    ".github/workflows/docker-publish-operator-node.yml": ("publish-node-sycl",),
}
IMAGE_WORKFLOW = ".github/workflows/release-image.yml"
# caller job -> (Dockerfile, stage, source stage)
IMAGE_CALLERS = {
    "publish-operator": ("docker/Dockerfile.operator", "operator", "source-export"),
    "publish-server": ("Dockerfile.go-server", "go-server", "source-export"),
    "publish-controller": ("docker/Dockerfile.controller", "controller", "source-export"),
    "publish-node": ("docker/Dockerfile.node", "node-cpu", "node-source-export"),
}
VALIDATED_INPUTS = ("tag", "is-latest", "recovery", "recipe-sha", "source-sha")

validation_snippets = (
    'expected_ref="refs/tags/$PUBLISH_TAG"',
    '"$GITHUB_REF" != "$expected_ref"',
    'scripts/release/verify-release-version.sh "$PUBLISH_TAG"',
    '"$(git rev-parse HEAD)" != "$GITHUB_SHA"',
    'releases/tags/$PUBLISH_TAG',
    ".published_at != null",
    # ADR-1347: only a recovery dispatch on the default branch may run away
    # from the tag, and tag runs still bind the workflow source to the tag.
    '"$GITHUB_EVENT_NAME" != workflow_dispatch',
    '"$GITHUB_REF" != "refs/heads/$DEFAULT_BRANCH"',
    '"$recovery" == false && "$(git rev-parse HEAD)" != "$GITHUB_SHA"',
    'echo "source_sha=$(git rev-parse HEAD)"',
)

VALIDATED = "needs.validate-release.outputs"
# ADR-1350: the recovery overlay is the build recipe, which includes the patches
# to the bundled FFmpeg. ADR-1513 / ADR-1514: the licence tooling the image build
# runs, the composite actions that collect its licence artifacts and the script
# that records the Debian libraries an image copies are recipe too. A source
# tree (core/, model/, ...) never is: the image must package the tag's source.
RECIPE_BASE = ("docker/", "Dockerfile.go-server", "ffmpeg-patches/")
RECIPE_PATHS = frozenset(
    RECIPE_BASE
    + (
        "tools/rc1-tester/image/",
        ".github/actions/",
        "scripts/ci/record-copied-debian-libs.sh",
        # Builds the oneAPI libvmaf of the SYCL node image.
        "scripts/ci/build-oneapi-libvmaf.sh",
    )
)


def overlays(block: str) -> list[list[str]]:
    """The paths of every `git checkout FETCH_HEAD --` in a job, continuations joined."""
    return [
        match.group(1).replace("\\\n", " ").split()
        for match in re.finditer(r"git checkout FETCH_HEAD -- ((?:[^\n]*\\\n)*[^\n]*)", block)
    ]

# The OCI revision label names the packaged source (the tag's commit), not the
# recipe commit a recovery run executes at (v1.0.0-rc.1's first recovered
# images said a919f359 instead of ce00cf24).
SOURCE_REVISION_LABEL = "            org.opencontainers.image.revision=${{{{ {}.source-sha }}}}\n"


def check_source_binding(relative_path: str, job: str, block: str, context: str) -> None:
    """The job builds the tag's source; `context` is where the validated values come from."""
    if f"ref: ${{{{ {context}.tag }}}}" not in block:
        raise AssertionError(f"{relative_path}: {job} does not check out validated tag")
    # The recovery overlay replaces only the build recipe, only in recovery.
    if f"        if: {context}.recovery == 'true'\n" not in block:
        raise AssertionError(f"{relative_path}: {job} recovery overlay is not recovery-only")
    if SOURCE_REVISION_LABEL.format(context) not in block:
        raise AssertionError(f"{relative_path}: {job} does not label the tag's source revision")
    found = overlays(block)
    if len(found) != 1:
        raise AssertionError(f"{relative_path}: {job} has {len(found)} recovery overlays, not one")
    paths = found[0]
    if tuple(paths[: len(RECIPE_BASE)]) != RECIPE_BASE:
        raise AssertionError(f"{relative_path}: {job} overlay {paths} lacks the recipe {RECIPE_BASE}")
    if len(set(paths)) != len(paths) or not set(paths) <= RECIPE_PATHS:
        raise AssertionError(f"{relative_path}: {job} overlays {paths}, not the build recipe only")


def job_block(jobs_text: str, job_prefix: str) -> str:
    """Return the body of the job named job_prefix, else of the single job whose name starts with it."""
    matches = list(
        re.finditer(
            rf"(?ms)^  ({re.escape(job_prefix)}[a-z0-9-]*):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)",
            jobs_text,
        )
    )
    if not matches:
        raise AssertionError(f"missing job matching {job_prefix}*")
    exact = [m for m in matches if m.group(1) == job_prefix]
    if exact:
        return exact[0].group(2)
    if len(matches) > 1:
        found = ", ".join(m.group(1) for m in matches)
        raise AssertionError(f"{job_prefix}* is ambiguous: matched {found}")
    return matches[0].group(2)


for relative_path, build_jobs in workflows.items():
    text = (root / relative_path).read_text(encoding="utf-8")
    head, jobs_text = text.split("\njobs:\n", maxsplit=1)
    if not re.search(
        r"(?ms)^  workflow_dispatch:\n.*?^      tag:\n.*?^        required: true$",
        head,
    ):
        raise AssertionError(f"{relative_path}: manual tag input is not required")
    if "default: \"dev\"" in head or "|| 'dev'" in head:
        raise AssertionError(f"{relative_path}: arbitrary dev publication remains enabled")

    validation = job_block(jobs_text, "validate-release")
    if "github.event.release.prerelease" in validation:
        raise AssertionError(
            f"{relative_path}: prerelease must come from the release API; a dispatch has no release payload"
        )
    for snippet in validation_snippets:
        if snippet not in validation:
            raise AssertionError(
                f"{relative_path}: validate-release missing {snippet!r}"
            )

    for job in build_jobs:
        block = job_block(jobs_text, job)
        if "    needs: validate-release\n" not in block:
            raise AssertionError(f"{relative_path}: {job} bypasses validate-release")
        check_source_binding(relative_path, job, block, VALIDATED)

    if relative_path.endswith("docker-publish-operator-node.yml"):
        # ADR-1349: every Go service image builds each architecture on a native
        # runner and merges the two digests; under QEMU the arm64 builds outran
        # (node) or neared (server, operator) their limits. One reusable
        # workflow does it for all of them, on values validate-release checked.
        callers = set(re.findall(r"(?m)^    uses: \./" + re.escape(IMAGE_WORKFLOW) + "$", jobs_text))
        if len(re.findall(r"(?m)^    uses: ", jobs_text)) != len(IMAGE_CALLERS) or len(callers) != 1:
            raise AssertionError(f"{relative_path}: other calls than {sorted(IMAGE_CALLERS)}")
        for job, (dockerfile, stage, source_stage) in IMAGE_CALLERS.items():
            caller = job_block(jobs_text, job)
            image = job.removeprefix("publish-")
            for snippet in (
                "    needs: validate-release\n",
                f"    uses: ./{IMAGE_WORKFLOW}\n",
                f"      name: {image}\n",
                f"      image: ${{{{ github.repository_owner }}}}/vmafx-{image}\n",
                f"      file: {dockerfile}\n      target: {stage}\n",
                f"      source-target: {source_stage}\n",
                *(f"      {name}: ${{{{ {VALIDATED}.{name} }}}}\n" for name in VALIDATED_INPUTS),
            ):
                if snippet not in caller:
                    raise AssertionError(f"{relative_path}: {job} lacks {snippet!r}")
        _, called = (root / IMAGE_WORKFLOW).read_text(encoding="utf-8").split("\njobs:\n", maxsplit=1)
        build = job_block(called, "build")
        check_source_binding(IMAGE_WORKFLOW, "build", build, "inputs")
        for snippet in (
            "runs-on: ${{ matrix.runner }}",
            "runner: ubuntu-26.04-arm",
            "push-by-digest=true",
        ):
            if snippet not in build:
                raise AssertionError(f"{IMAGE_WORKFLOW}: build lacks {snippet!r}")
        if "setup-qemu-action" in build:
            raise AssertionError(f"{IMAGE_WORKFLOW}: build still emulates arm64 with QEMU")
        publish = job_block(called, "publish")
        for snippet in (
            "    needs: build\n",
            "        id: index\n        uses: ./.github/actions/merge-platform-index\n",
            "          image: ${{ env.REGISTRY }}/${{ inputs.image }}\n",
            "          subject-digest: ${{ steps.index.outputs.digest }}\n",
        ):
            if snippet not in publish:
                raise AssertionError(f"{IMAGE_WORKFLOW}: publish lacks {snippet!r}")
        merge_step = re.search(
            r"uses: \./\.github/actions/merge-platform-index\n        with:\n((?:          [^\n]*\n)+)",
            publish,
        )
        if merge_step is None or "platforms:" in merge_step.group(1):
            raise AssertionError(f"{IMAGE_WORKFLOW}: publish overrides the two-platform count")
        # The merge itself lives in one composite action (HISS-19): it must
        # refuse anything but the two native platform digests and build the
        # index from them.
        merge = (root / ".github/actions/merge-platform-index/action.yml").read_text(encoding="utf-8")
        for snippet in (
            'if [[ "${#digests[@]}" -ne "${PLATFORMS}" ]]; then',
            "    default: \"2\"\n",
            "docker buildx imagetools create",
        ):
            if snippet not in merge:
                raise AssertionError(f"merge-platform-index action lacks {snippet!r}")

    if "ref: ${{ github.event.release.tag_name || github.ref }}" in jobs_text:
        raise AssertionError(f"{relative_path}: independent event-ref checkout remains")
    print(f"PASS: {relative_path} binds every image build to one published tag")
PY
