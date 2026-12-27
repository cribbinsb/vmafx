#!/usr/bin/env bash
# Regression test for protected publication environments and exact tag identities.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../../.." && pwd)"

python3 - "$REPO_ROOT" <<'PY'
from copy import deepcopy
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

root = Path(sys.argv[1])
workflow_paths = (
    ".github/workflows/supply-chain.yml",
    ".github/workflows/docker-publish-production.yml",
    ".github/workflows/docker-publish-operator-node.yml",
    ".github/workflows/release-image.yml",
)
# The reusable workflow that builds, signs and attests the multi-platform images
# (SLSA Build Level 3). A job that calls it cannot carry `environment:`; the
# called jobs do, and they hold the credentials.
IMAGE_WORKFLOW = workflow_paths[3]
IMAGE_WORKFLOW_CALL = f"./{IMAGE_WORKFLOW}"
CALLER_GUARD = "github.repository == 'vidiko/vmafx'"
# ADR-1356: GitHub-native build provenance. Job -> (the job whose `hashes`
# output names the subjects, the workflow artifact carrying the bundle).
PROVENANCE_JOBS = {
    "provenance": ("collect-artifacts", "vmafx-build-provenance"),
    "mcp-provenance": ("mcp-build", "vmaf-mcp-provenance"),
}
ATTEST_USES = re.compile(
    r"(?m)^        uses: actions/attest-build-provenance@[0-9a-f]{40}$"
)
# The organisation requires every action, nested ones included, to be pinned
# to a full commit SHA. slsa-github-generator calls its own sub-actions by
# tag, so it can never run there (v1.0.0-rc.2).
USES_LINE = re.compile(r"(?m)^\s*(?:- )?uses:\s+(\S+)\s*$")
PINNED_REF = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
# Actions a workflow that signs images may use. None restores a shared cache:
# setup-buildx-action has one, which `cache-binary: false` turns off, and
# build-push-action uses one only with the cache inputs refused below.
CACHE_FREE_ACTIONS = {
    "actions/attest",
    "actions/attest-build-provenance",
    "actions/checkout",
    "actions/download-artifact",
    "actions/upload-artifact",
    "anchore/sbom-action/download-syft",
    "docker/build-push-action",
    "docker/login-action",
    "docker/metadata-action",
    "docker/setup-buildx-action",
    "sigstore/cosign-installer",
}
VERIFY_TARGETS = {
    "docker-publish-production.yml": (
        '"${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}@'
        '${{ needs.build-cpu.outputs.digest }}"',
        '"${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}@${digest}"',
        '"${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}@'
        '${{ needs.build-server.outputs.digest }}"',
    ),
    "docker-publish-operator-node.yml": (
        '"${{ env.REGISTRY }}/${{ env.OPERATOR_IMAGE }}@'
        '${{ needs.publish-operator.outputs.digest }}"',
        '"${{ env.REGISTRY }}/${{ env.SERVER_IMAGE }}@'
        '${{ needs.publish-server.outputs.digest }}"',
        '"${{ env.REGISTRY }}/${{ env.CONTROLLER_IMAGE }}@'
        '${{ needs.publish-controller.outputs.digest }}"',
        '"${{ env.REGISTRY }}/${{ env.NODE_IMAGE }}@'
        '${{ needs.publish-node.outputs.digest }}"',
        '"${{ env.REGISTRY }}/${{ env.NODE_IMAGE }}@'
        '${{ needs.publish-node-sycl.outputs.digest }}"',
    ),
}


def jobs(text: str) -> dict[str, str]:
    _, jobs_text = text.split("\njobs:\n", maxsplit=1)
    candidate_count = len(re.findall(r"(?m)^  \S[^\n]*:\n", jobs_text))
    matches = list(
        re.finditer(
            r'''(?m)^  (?:"([A-Za-z_][A-Za-z0-9_-]*)"|'''
            r"'([A-Za-z_][A-Za-z0-9_-]*)'|"
            r"([A-Za-z_][A-Za-z0-9_-]*)):\n",
            jobs_text,
        )
    )
    if len(matches) != candidate_count:
        raise AssertionError("workflow contains an unparseable job identifier")
    identifiers = [next(group for group in match.groups() if group) for match in matches]
    if len(set(identifiers)) != len(identifiers):
        raise AssertionError("workflow contains duplicate job identifiers")
    return {
        identifiers[index]: jobs_text[
            match.end() : matches[index + 1].start()
            if index + 1 < len(matches)
            else len(jobs_text)
        ]
        for index, match in enumerate(matches)
    }


def active_text(text: str) -> str:
    return "\n".join(line.split("#", maxsplit=1)[0].rstrip() for line in text.splitlines())


# PyPI jobs run in pypi-publish, the environment bound to the Trusted Publisher.
PYPI_JOBS = ("mcp-publish-pypi", "vmafx-publish-pypi")


def require_environment(relative_path: str, job: str, block: str, expected: str) -> None:
    if not re.search(rf"(?m)^    environment:\s+{re.escape(expected)}$", block):
        raise AssertionError(
            f"{relative_path}: write-bearing job {job} is not bound to {expected}"
        )


def validate_workflow_permissions(relative_path: str, workflow: str) -> None:
    header, _ = workflow.split("\njobs:\n", maxsplit=1)
    lines = header.splitlines()
    permission_indexes = [
        index for index, line in enumerate(lines) if line.startswith("permissions:")
    ]
    if len(permission_indexes) != 1:
        raise AssertionError(
            f"{relative_path}: expected one workflow-level permissions policy"
        )
    index = permission_indexes[0]
    if lines[index] == "permissions: {}":
        return
    if lines[index] != "permissions:":
        raise AssertionError(f"{relative_path}: scalar workflow permissions are forbidden")

    entries: list[tuple[str, str]] = []
    for line in lines[index + 1 :]:
        if not line.startswith("  "):
            break
        match = re.fullmatch(r"  ([a-z0-9-]+): (read|write|none)", line)
        if match is None:
            raise AssertionError(
                f"{relative_path}: workflow permission line is not parseable: {line}"
            )
        entries.append((match.group(1), match.group(2)))
    if not entries or len(dict(entries)) != len(entries):
        raise AssertionError(f"{relative_path}: workflow permissions are empty or duplicated")
    write_scopes = [scope for scope, access in entries if access == "write"]
    if write_scopes:
        raise AssertionError(
            f"{relative_path}: workflow-level write scopes are forbidden: {write_scopes}"
        )


def validate_pinned_uses(relative_path: str, workflow: str) -> None:
    for ref in USES_LINE.findall(workflow):
        if ref.startswith("./"):
            continue
        if "slsa-framework/slsa-github-generator" in ref:
            raise AssertionError(
                f"{relative_path}: slsa-github-generator cannot run under "
                "sha_pinning_required; use actions/attest-build-provenance"
            )
        if not PINNED_REF.fullmatch(ref):
            raise AssertionError(
                f"{relative_path}: `uses: {ref}` is not pinned to a full commit SHA"
            )


def validate_provenance_job(relative_path: str, job: str, block: str) -> None:
    build_job, artifact = PROVENANCE_JOBS[job]
    bundle = f"provenance/{artifact}.sigstore.json"
    expected_permissions = {
        "attestations": "write",
        "contents": "read",
        "id-token": "write",
    }
    permissions = dict(
        re.findall(r"(?m)^      ([a-z0-9-]+): (read|write|none)$", block)
    )
    if permissions != expected_permissions:
        raise AssertionError(
            f"{relative_path}: {job} permissions are {permissions}, "
            f"expected {expected_permissions}"
        )
    if re.search(r"(?m)^    uses:", block):
        raise AssertionError(f"{relative_path}: {job} must not be a reusable-workflow call")
    if len(ATTEST_USES.findall(block)) != 1:
        raise AssertionError(
            f"{relative_path}: {job} must run SHA-pinned attest-build-provenance once"
        )
    required_fragments = (
        # Subjects come from the build job's digests, checked against the bytes.
        f"SUBJECT_HASHES: ${{{{ needs.{build_job}.outputs.hashes }}}}\n",
        "subject-checksums: ${{ steps.subjects.outputs.checksums }}\n",
        "BUNDLE: ${{ steps.attest.outputs.bundle-path }}\n",
        # The staged bundle passes the documented consumer recipe.
        "gh attestation verify ",
        '--signer-workflow "$GITHUB_REPOSITORY/.github/workflows/supply-chain.yml"',
        '--source-ref "refs/tags/$RELEASE_TAG"',
        f"staged={bundle}\n",
        f"          name: {artifact}\n",
        # Both forms upload: the Sigstore bundle and its .intoto.jsonl twin (ADR-3316).
        "          path: |\n"
        f"            {bundle}\n"
        f"            {bundle.replace('.sigstore.json', '.intoto.jsonl')}\n",
    )
    for fragment in required_fragments:
        if fragment not in block:
            raise AssertionError(f"{relative_path}: {job} lost {fragment.strip()!r}")
    for forbidden in ("subject-path:", "push-to-registry:", "softprops/action-gh-release@"):
        if forbidden in block:
            raise AssertionError(f"{relative_path}: {job} must not use {forbidden}")


def validate_attachment(block: str) -> None:
    _, steps_text = block.split("\n    steps:\n", maxsplit=1)
    step_count = len(re.findall(r"(?m)^      - ", steps_text))
    # Download, its Gitea twin (ADR-3368), the asset check, the release upload.
    if step_count != 4:
        raise AssertionError(
            f"supply-chain.yml attachment job must have exactly 4 steps, got {step_count}"
        )
    if block.count("actions/download-artifact@") != 2:
        raise AssertionError(
            "supply-chain.yml attachment job must use download-artifact exactly twice "
            "(the download and its Gitea twin)"
        )
    if block.count("softprops/action-gh-release@") != 1:
        raise AssertionError(
            "supply-chain.yml attachment job must use action-gh-release exactly once"
        )

    needs_match = re.search(
        r"(?m)^    needs:\n(?P<body>(?:      - [a-z0-9-]+\n)+)", block
    )
    if needs_match is None:
        raise AssertionError("supply-chain.yml attachment dependencies are not parseable")
    needs = {
        line.strip().removeprefix("- ")
        for line in needs_match.group("body").splitlines()
    }
    missing_needs = set(PROVENANCE_JOBS) - needs
    if missing_needs:
        raise AssertionError(
            f"supply-chain.yml attachment does not wait for {sorted(missing_needs)}"
        )

    download_matches = list(
        re.finditer(
        r"(?ms)^      - if: \$\{\{ env\.GITEA_ACTIONS != 'true' \}\}\n"
        r"        uses: actions/download-artifact@[a-f0-9]{40}.*?"
        r"(?=^      - |\Z)",
        block,
        )
    )
    if len(download_matches) != 1:
        raise AssertionError(
            "supply-chain.yml attachment job must have one artifact download off Gitea"
        )
    download = download_matches[0].group(0)
    twin_match = re.search(
        r"(?ms)^      - name: Download artifact \(Gitea\)\n"
        r"        if: \$\{\{ env\.GITEA_ACTIONS == 'true' \}\}\n"
        r"        uses: actions/download-artifact@a9bc5e6ef2cb54c177f32aa5726adaa15e7e2d59.*?"
        r"(?=^      - |\Z)",
        block,
    )
    if twin_match is None or twin_match.start() != download_matches[0].end():
        raise AssertionError(
            "supply-chain.yml attachment download has no v3 Gitea twin right after it"
        )
    with_lines = lambda text: [ln for ln in text.splitlines() if ln.startswith("        with:")]
    if with_lines(twin_match.group(0)) != with_lines(download):
        raise AssertionError("supply-chain.yml Gitea twin downloads other inputs")
    if not (
        "          path: dist/\n" in download
        or re.search(r"(?m)^        with: \{ path: dist/ \}$", download)
    ):
        raise AssertionError("supply-chain.yml does not download all artifacts under dist/")
    if re.search(r"(?m)^          (name|pattern):", download):
        raise AssertionError("supply-chain.yml filters the all-artifact download")
    if re.search(r"(?m)^          merge-multiple:\s+true$", download):
        raise AssertionError("supply-chain.yml flattens artifact directories")

    require_step_match = re.search(
        r"(?ms)^      - name: Require every release asset and matching signature\n"
        r".*?(?=^      - |\Z)",
        block,
    )
    release_step_matches = list(
        re.finditer(
            r"(?ms)^      - uses: softprops/action-gh-release@[a-f0-9]{40}.*?"
            r"(?=^      - |\Z)",
            block,
        )
    )
    if require_step_match is None or len(release_step_matches) != 1:
        raise AssertionError("supply-chain.yml attachment steps are not parseable")
    if not (
        twin_match.end()
        <= require_step_match.start()
        < release_step_matches[0].start()
    ):
        raise AssertionError("supply-chain.yml attachment steps are out of order")
    require_step = require_step_match.group(0)
    release_step = release_step_matches[0].group(0)
    required_match = re.search(
        r"(?ms)^          required=\(\n(?P<body>.*?)^          \)\n",
        require_step,
    )
    files_match = re.search(
        r"(?m)^          files: \|\n"
        r"(?P<body>(?:            \S[^\n]*(?:\n|\Z))+)",
        release_step,
    )
    if required_match is None or files_match is None:
        raise AssertionError("supply-chain.yml attachment lists are not parseable")
    required = {line.strip() for line in required_match.group("body").splitlines()}
    files = {line.strip() for line in files_match.group("body").splitlines()}
    provenance_paths = [
        f"dist/{artifact}/{artifact}.{suffix}"
        for _, artifact in PROVENANCE_JOBS.values()
        # The Sigstore bundle and its .intoto.jsonl form (ADR-3316).
        for suffix in ("sigstore.json", "intoto.jsonl")
    ]
    expected_files = {
        "dist/release-artifacts/*",
        "dist/sbom/*",
        "dist/signatures/*",
        "dist/mcp-dist/*",
        "dist/mcp-signatures/*",
        *provenance_paths,
    }
    if files != expected_files:
        raise AssertionError(
            "supply-chain.yml release asset set drifted: "
            f"expected {sorted(expected_files)}, got {sorted(files)}"
        )
    for artifact_path in provenance_paths:
        if artifact_path not in required:
            raise AssertionError(f"supply-chain.yml does not require {artifact_path}")
        if artifact_path not in files:
            raise AssertionError(f"supply-chain.yml does not attach {artifact_path}")


def called_workflow(block: str) -> str | None:
    match = re.search(r"(?m)^    uses:\s+(\S+)$", block)
    return match.group(1) if match else None


def validate_no_shared_cache(relative_path: str, texts: dict[str, str]) -> None:
    """No image signed here takes layers or tools that another build left.

    SLSA Build Level 3 ("Isolated") asks that one build cannot feed a cache
    that another build uses. The local actions a workflow calls count too.
    """
    text = active_text(texts[relative_path])
    if re.search(r"\bcache-(?:from|to)\b|\btype=gha\b", text):
        raise AssertionError(f"{relative_path}: a signing job uses a shared cache")
    if re.search(r"\bdocker\s+(?:buildx\s+)?(?:build|bake)\b", text):
        raise AssertionError(f"{relative_path}: an image is built outside build-push-action")
    for used in re.findall(r"(?m)^\s*(?:- )?uses:\s+(\S+)", text):
        if used == IMAGE_WORKFLOW_CALL:
            continue
        if used.startswith("./"):
            action = f"{used[2:]}/action.yml"
            if action not in texts:
                raise AssertionError(f"{relative_path}: {used} is not checked for a cache")
            validate_no_shared_cache(action, {**texts, relative_path: ""})
        elif used.partition("@")[0] not in CACHE_FREE_ACTIONS:
            raise AssertionError(f"{relative_path}: {used} may restore a shared cache")
    if text.count("docker/setup-buildx-action@") != text.count("cache-binary: false"):
        raise AssertionError(f"{relative_path}: buildx may come from a shared cache")


def validate_image_workflow(texts: dict[str, str]) -> None:
    """The called workflow signs what it built; only its caller can start it."""
    text = active_text(texts[IMAGE_WORKFLOW])
    triggers = re.search(r"(?ms)^on:\n(.*?)(?=^\S)", text)
    if triggers is None or re.findall(r"(?m)^  (\S+):", triggers.group(1)) != ["workflow_call"]:
        raise AssertionError(f"{IMAGE_WORKFLOW}: must be started by workflow_call only")
    blocks = jobs(text)
    if set(blocks) != {"build", "publish"}:
        raise AssertionError(f"{IMAGE_WORKFLOW}: unexpected jobs {sorted(blocks)}")
    build = blocks["build"]
    if "download-artifact" in build:
        raise AssertionError(f"{IMAGE_WORKFLOW}: the build job imports an artifact")
    validate_no_shared_cache(IMAGE_WORKFLOW, texts)
    # Built, signed and attested in one job, in this order, all on one digest.
    position = -1
    for snippet in (
        "        id: push\n",
        "        uses: docker/build-push-action@",
        "DIGEST: ${{ steps.push.outputs.digest }}\n",
        'cosign sign --yes "${IMAGE}@${DIGEST}"\n',
        "        uses: actions/attest-build-provenance@",
        "subject-digest: ${{ steps.push.outputs.digest }}\n",
    ):
        found = build.find(snippet, position + 1)
        if found < 0:
            raise AssertionError(f"{IMAGE_WORKFLOW}: build lacks {snippet.strip()!r} in order")
        position = found
    if "continue-on-error" in text:
        raise AssertionError(f"{IMAGE_WORKFLOW}: a failed step must fail the image")
    for job, block in blocks.items():
        if not re.search(r"(?m)^    environment:\s+release-publish$", block):
            raise AssertionError(f"{IMAGE_WORKFLOW}: {job} is not bound to release-publish")
        # Any repository can call a public reusable workflow, and the run then
        # signs as this file. Only a call from this repository may start a job.
        if re.findall(r"(?m)^    if:.*$", block) != [f"    if: {CALLER_GUARD}"]:
            raise AssertionError(f"{IMAGE_WORKFLOW}: {job} runs for a call from any repository")
        validate_signing_steps(job, block)


def validate_signing_steps(job: str, block: str) -> None:
    """A step that signs or attests carries no condition that could skip it."""
    steps = re.split(r"(?m)^(?=      - )", block)[1:]
    for step in steps:
        signs = "cosign sign" in step or "cosign attest" in step or "actions/attest" in step
        if signs and re.search(r"(?m)^(?:      - |        )if:", step):
            raise AssertionError(f"{IMAGE_WORKFLOW}: {job} can skip a signing step")


def validate_images_gate(relative_path: str, text: str) -> None:
    """The closing job of the operator workflow requires every need to succeed.

    The job may hold its one check step and nothing else: a condition, a
    tolerated failure, another shell or an early exit would all let a failed
    image pass.
    """
    block = jobs(text)["all-images"]
    needs = re.search(r"(?m)^    needs:\n((?:      - \S+\n)+)", block)
    if needs is None:
        raise AssertionError(f"{relative_path}: all-images names no needs")
    head, steps = block.split("    steps:\n", 1)
    if re.findall(r"(?m)^    ([\w-]+):", head) != ["name", "if", "needs", "runs-on", "timeout-minutes"]:
        raise AssertionError(f"{relative_path}: all-images has another job setting")
    if re.search(r"(?m)^    if: always\(\) && \([^|]*(?:\|\|[^|]*)?\)$", head) is None:
        raise AssertionError(f"{relative_path}: all-images can skip after a failed image")
    checks = "".join(
        f'          if [[ "${{{{ needs.{need}.result }}}}" != "success" ]]; then\n'
        f'            echo "{need} failed"\n'
        "            exit 1\n"
        "          fi\n"
        for need in re.findall(r"- (\S+)", needs.group(1))
    )
    expected = (
        "      - name: Check results\n        run: |\n"
        f'{checks}          echo "All images published and smoke-tested."\n'
    )
    if steps.rstrip("\n") != expected.rstrip("\n"):
        raise AssertionError(f"{relative_path}: all-images must only check every needed result")


def validate_docker_identities(relative_path: str, text: str) -> None:
    if "--certificate-identity-regexp" in text or "@.*" in text:
        raise AssertionError(f"{relative_path}: broad certificate identity remains")
    # The signer is this run's own workflow at GITHUB_REF: the release tag, or
    # the default branch for an ADR-1347 recovery dispatch. validate-release
    # admits no other ref, so the identity stays exact without a regexp.
    # An image the reusable workflow builds carries that workflow's identity.
    blocks = jobs(text)

    def expected_identity(target: str) -> str:
        producer = re.search(r"needs\.([a-z0-9-]+)\.outputs\.digest", target)
        called = called_workflow(blocks[producer.group(1)]) if producer else None
        signer = Path(called or relative_path).name
        return f"https://github.com/vidiko/vmafx/.github/workflows/{signer}@${{GITHUB_REF}}"

    lines = text.splitlines()
    commands: list[list[str]] = []
    index = 0
    while index < len(lines):
        if re.match(r"^\s+cosign verify \\$", lines[index]):
            command = [lines[index]]
            while command[-1].rstrip().endswith("\\"):
                index += 1
                if index >= len(lines):
                    raise AssertionError(f"{relative_path}: truncated cosign verifier")
                command.append(lines[index])
            commands.append(command)
        index += 1

    expected_targets = VERIFY_TARGETS[Path(relative_path).name]
    if len(commands) != len(expected_targets):
        raise AssertionError(
            f"{relative_path}: expected {len(expected_targets)} cosign verifiers, "
            f"got {len(commands)}"
        )
    # The count is derived from the workflow too: every publish-<image> job
    # must have its digest verified, so a new image cannot ship unverified and
    # the table above cannot drift from the jobs.
    published = set(re.findall(r"(?m)^  (publish-[a-z0-9-]+):$", text))
    verified = {
        match
        for command in commands
        for match in re.findall(r"needs\.(publish-[a-z0-9-]+)\.outputs\.digest", " ".join(command))
    }
    if Path(relative_path).name == "docker-publish-operator-node.yml" and published != verified:
        raise AssertionError(
            f"{relative_path}: publish jobs {sorted(published - verified)} have no cosign verifier"
        )
    expected_issuer = (
        "--certificate-oidc-issuer "
        "https://token.actions.githubusercontent.com \\"
    )
    for verifier_index, (command, expected_target) in enumerate(
        zip(commands, expected_targets, strict=True), start=1
    ):
        normalized = [line.strip() for line in command]
        identity = expected_identity(expected_target)
        # The identity of a reusable workflow does not say who called it.
        caller = (
            ["--certificate-github-workflow-repository vidiko/vmafx \\"]
            if Path(IMAGE_WORKFLOW).name in identity
            else []
        )
        expected_command = [
            "cosign verify \\",
            "--certificate-identity \\",
            f'"{identity}" \\',
            *caller,
            expected_issuer,
            expected_target,
        ]
        if normalized != expected_command:
            raise AssertionError(
                f"{relative_path}: verifier {verifier_index} command drifted; "
                f"expected {expected_command}, got {normalized}"
            )


def validate(texts: dict[str, str]) -> None:
    parsed = {
        relative_path: jobs(active_text(text))
        for relative_path, text in texts.items()
        if relative_path in workflow_paths
    }
    for relative_path, blocks in parsed.items():
        if relative_path != IMAGE_WORKFLOW and "    environment:" in blocks["validate-release"]:
            raise AssertionError(f"{relative_path}: read-only validation is environment-gated")
        workflow = active_text(texts[relative_path])
        validate_workflow_permissions(relative_path, workflow)
        validate_pinned_uses(relative_path, workflow)
        if re.search(
            r"(?m)^    permissions:[ \t]+(?!\{\}[ \t]*$)\S",
            workflow,
        ):
            raise AssertionError(f"{relative_path}: scalar permissions policy is forbidden")

        for job, block in blocks.items():
            write_scopes = re.findall(
                r"(?m)^      ([a-z0-9-]+): (?:write|\"write\"|'write')$",
                block,
            )
            if job in PROVENANCE_JOBS:
                if relative_path != workflow_paths[0]:
                    raise AssertionError(f"{relative_path}: unexpected job {job}")
                validate_provenance_job(relative_path, job, block)
            if not write_scopes:
                continue
            called = called_workflow(block)
            if called is not None:
                if called != IMAGE_WORKFLOW_CALL:
                    raise AssertionError(
                        f"{relative_path}: {job} hands write scopes to {called}, "
                        f"not {IMAGE_WORKFLOW_CALL}"
                    )
                continue
            expected = "pypi-publish" if job in PYPI_JOBS else "release-publish"
            require_environment(relative_path, job, block, expected)

    supply_blocks = parsed[workflow_paths[0]]
    if "crates-publish" not in supply_blocks:
        raise AssertionError("supply-chain.yml lost the Rust crate publisher")
    require_environment(
        workflow_paths[0], "crates-publish", supply_blocks["crates-publish"], "release-publish"
    )
    if "crates-verify" not in supply_blocks:
        raise AssertionError("supply-chain.yml lost the Rust crate verifier")
    verify_block = supply_blocks["crates-verify"]
    if "environment:" in verify_block:
        raise AssertionError("crates-verify must not be bound to a deployment environment")
    if "id-token: write" in verify_block:
        raise AssertionError("crates-verify must not carry id-token write permission")
    if "crates-verify" not in supply_blocks["crates-publish"].split("steps:\n")[0]:
        raise AssertionError("crates-publish must depend on crates-verify in needs")
    if "--no-verify" not in supply_blocks["crates-publish"]:
        raise AssertionError("crates-publish must use --no-verify")
    missing_jobs = set(PROVENANCE_JOBS) - set(supply_blocks)
    if missing_jobs:
        raise AssertionError(f"supply-chain.yml lost provenance jobs {sorted(missing_jobs)}")
    validate_attachment(supply_blocks["attach-to-release"])
    validate_image_workflow(texts)
    validate_images_gate(workflow_paths[2], active_text(texts[workflow_paths[2]]))
    validate_no_shared_cache(workflow_paths[2], texts)
    for relative_path in workflow_paths[1:3]:
        validate_docker_identities(relative_path, active_text(texts[relative_path]))


def expect_rejected(name: str, texts: dict[str, str]) -> None:
    try:
        validate(texts)
    except AssertionError:
        print(f"PASS: rejected fixture with {name}")
        return
    raise AssertionError(f"broken fixture unexpectedly passed: {name}")


def check_crate_version_queries(block: str) -> None:
    """Run the workflow's version checks with stub HTTP results, never credentials."""
    step = block.split("      - name: Check immutable crate versions\n", 1)[1]
    step = step.split("\n      - ", 1)[0]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    cases = (
        ("both absent", "404", "404", 0, True, True),
        ("already published", "200", "200", 0, False, False),
        ("partial recovery", "200", "404", 0, False, True),
        ("only sys missing", "404", "200", 0, True, False),
        ("server failure", "503", "404", 1, False, False),
        ("wrapper query failure", "200", "429", 1, False, False),
        ("transport failure", "timeout", "404", 28, False, False),
    )
    with tempfile.TemporaryDirectory(prefix="rust-publication-test-") as directory:
        temporary = Path(directory)
        for crate in ("vmafx-sys", "vmafx"):
            manifest = temporary / "bindings/rust" / crate / "Cargo.toml"
            manifest.parent.mkdir(parents=True)
            manifest.write_text('[package]\nversion = "0.1.0"\n', encoding="utf-8")
        for name, sys_status, wrapper_status, expected_rc, sys_missing, wrapper_missing in cases:
            output = temporary / "outputs"
            output.write_text("", encoding="utf-8")
            # A shell function shadows curl; the test cannot contact crates.io.
            stub = f'''\
                curl() {{
                  case "${{@: -1}}" in
                    https://crates.io/api/v1/crates/vmafx-sys/0.1.0) status={sys_status} ;;
                    https://crates.io/api/v1/crates/vmafx/0.1.0) status={wrapper_status} ;;
                    *) return 99 ;;
                  esac
                  if [[ "$status" == timeout ]]; then return 28; fi
                  printf '%s' "$status"
                }}
                RUNNER_TEMP={directory!r}
                GITHUB_OUTPUT={str(output)!r}
                '''
            result = subprocess.run(
                ["bash", "-c", textwrap.dedent(stub) + script],
                cwd=temporary, capture_output=True, text=True, timeout=10, check=False,
            )
            if result.returncode != expected_rc:
                raise AssertionError(f"{name}: exit {result.returncode}: {result.stderr}")
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            if expected_rc == 0:
                expected = {
                    "vmafx-sys": str(sys_missing).lower(),
                    "vmafx": str(wrapper_missing).lower(),
                    "publish": str(sys_missing or wrapper_missing).lower(),
                }
                if outputs != expected:
                    raise AssertionError(f"{name}: expected {expected}, got {outputs}")
            elif "publish" in outputs:
                raise AssertionError(f"{name}: failed query enabled publication")
            print(f"PASS: Rust crate version query: {name}")


texts = {
    relative_path: (root / relative_path).read_text(encoding="utf-8")
    for relative_path in workflow_paths
}
for used in re.findall(r"uses:\s+\./(\.github/actions/\S+)", "".join(texts.values())):
    action_path = f"{used}/action.yml"
    texts[action_path] = (root / action_path).read_text(encoding="utf-8")
validate(texts)

supply_path = workflow_paths[0]
crate_block = jobs(texts[supply_path])["crates-publish"]
check_crate_version_queries(crate_block)
unprotected_crates = deepcopy(texts)
unprotected_crates[supply_path] = unprotected_crates[supply_path].replace(
    crate_block, crate_block.replace("    environment: release-publish\n", "", 1), 1
)
expect_rejected("Rust crate publisher without release-publish", unprotected_crates)

missing_crates = deepcopy(texts)
missing_crates[supply_path] = missing_crates[supply_path].replace(
    "  crates-publish:\n" + crate_block, "", 1
)
expect_rejected("a missing Rust crate publisher", missing_crates)

unverified_publish = deepcopy(texts)
unverified_publish[supply_path] = unverified_publish[supply_path].replace(
    "--no-verify", "--reverify", 1
)
expect_rejected("Rust crate publisher without --no-verify", unverified_publish)

verify_with_creds = deepcopy(texts)
verify_with_creds[supply_path] = verify_with_creds[supply_path].replace(
    "  crates-verify:\n",
    "  crates-verify:\n    permissions:\n      id-token: write\n",
    1
)
expect_rejected("Rust crate verifier with id-token permission", verify_with_creds)

production_path = workflow_paths[1]
bad_identity = deepcopy(texts)
expected_identity = (
    "https://github.com/vidiko/vmafx/.github/workflows/"
    "docker-publish-production.yml@${GITHUB_REF}"
)
bad_identity[production_path] = bad_identity[production_path].replace(
    expected_identity,
    "https://github.com/evil/other/.github/workflows/other.yml@refs/tags/${PUBLISH_TAG}",
    1,
)
expect_rejected("one wrong certificate identity", bad_identity)

# The vmafx wheel publisher must stay in the Trusted Publisher environment.
wrong_pypi_environment = deepcopy(texts)
vmafx_pypi_job = wrong_pypi_environment[workflow_paths[0]].split("\n  vmafx-publish-pypi:\n", 1)
if len(vmafx_pypi_job) != 2:
    raise AssertionError("supply-chain.yml lost the vmafx-publish-pypi job")
wrong_pypi_environment[workflow_paths[0]] = (
    vmafx_pypi_job[0]
    + "\n  vmafx-publish-pypi:\n"
    + vmafx_pypi_job[1].replace(
        "    environment: pypi-publish\n", "    environment: release-publish\n", 1
    )
)
expect_rejected("the vmafx PyPI job outside pypi-publish", wrong_pypi_environment)

# A verifier pinned to the tag ref can never match a recovery run's signature,
# which carries the default branch (ADR-1347; v1.0.0-rc.1's smoke test failed so).
tag_bound_identity = deepcopy(texts)
tag_bound_identity[production_path] = tag_bound_identity[production_path].replace(
    expected_identity,
    expected_identity.replace("${GITHUB_REF}", "refs/tags/${PUBLISH_TAG}"),
    1,
)
expect_rejected("a verifier bound to the tag ref", tag_bound_identity)

misbound_identities = deepcopy(texts)
identity_clause_pattern = re.compile(
    rf'(?m)^[ \t]+--certificate-identity \\\n'
    rf'[ \t]+"{re.escape(expected_identity)}" \\\n'
)
identity_clauses = list(identity_clause_pattern.finditer(misbound_identities[production_path]))
if len(identity_clauses) != 3:
    raise AssertionError("identity-clause fixture anchors are absent")
first_clause = identity_clauses[0].group(0)
second_clause = identity_clauses[1]
misbound = (
    misbound_identities[production_path][: second_clause.start()]
    + misbound_identities[production_path][second_clause.end() :]
)
misbound_identities[production_path] = (
    misbound[: identity_clauses[0].end()]
    + first_clause
    + misbound[identity_clauses[0].end() :]
)
expect_rejected("certificate identities detached from verifiers", misbound_identities)

unsafe_cosign = deepcopy(texts)
issuer_line = (
    "            --certificate-oidc-issuer "
    "https://token.actions.githubusercontent.com \\\n"
)
if issuer_line not in unsafe_cosign[production_path]:
    raise AssertionError("unsafe-cosign fixture anchor is absent")
unsafe_cosign[production_path] = unsafe_cosign[production_path].replace(
    issuer_line,
    issuer_line + "            --insecure-ignore-tlog \\\n",
    1,
)
expect_rejected("unsafe extra cosign verifier flag", unsafe_cosign)

write_all = deepcopy(texts)
write_all[production_path], replacements = re.subn(
    r"(?m)^    environment: release-publish\n"
    r"    permissions:\n"
    r"(?:      [a-z0-9-]+: (?:read|write)(?:\s+#.*)?\n)+",
    "    permissions: write-all\n",
    write_all[production_path],
    count=1,
)
if replacements != 1:
    raise AssertionError("write-all fixture mutation did not apply")
expect_rejected("unprotected permissions: write-all", write_all)

quoted_writes = deepcopy(texts)
quoted_writes[production_path], environment_removals = re.subn(
    r"(?m)^    environment: release-publish\n",
    "",
    quoted_writes[production_path],
)
quoted_writes[production_path], quoted_write_count = re.subn(
    r"(?m)^(      [a-z0-9-]+): write(?P<comment>\s+#.*)?$",
    r'\1: "write"\g<comment>',
    quoted_writes[production_path],
)
if environment_removals == 0 or quoted_write_count == 0:
    raise AssertionError("quoted-write fixture mutation did not apply")
expect_rejected("unprotected quoted write scopes", quoted_writes)

top_level_write = deepcopy(texts)
top_level_write[production_path], replacements = re.subn(
    r"(?m)^permissions:\n(?:  [a-z0-9-]+: (?:read|write|none)\n)+",
    "permissions:\n  contents: write\n",
    top_level_write[production_path],
    count=1,
)
if replacements != 1:
    raise AssertionError("top-level write fixture mutation did not apply")
expect_rejected("workflow-level contents write", top_level_write)

underscore_job = deepcopy(texts)
job_anchor = "\n  smoke-test:\n"
if underscore_job[production_path].count(job_anchor) != 1:
    raise AssertionError("underscore-job fixture anchor is not unique")
underscore_job[production_path] = underscore_job[production_path].replace(
    job_anchor,
    """
  unprotected_writer:
    runs-on: ubuntu-latest
    permissions:
      packages: "write"
    steps:
      - run: echo unsafe
"""
    + job_anchor,
    1,
)
expect_rejected("underscore-named unprotected writer", underscore_job)

commented_provenance = deepcopy(texts)
native_path = (
    "dist/vmafx-build-provenance/"
    "vmafx-build-provenance.sigstore.json"
)
last_index = commented_provenance[workflow_paths[0]].rfind(f"            {native_path}")
if last_index < 0:
    raise AssertionError("provenance fixture mutation anchor is absent")
commented_provenance[workflow_paths[0]] = (
    commented_provenance[workflow_paths[0]][:last_index]
    + f"            # {native_path}"
    + commented_provenance[workflow_paths[0]][last_index + 12 + len(native_path) :]
)
expect_rejected("commented-out provenance attachment", commented_provenance)

extra_protected_step = deepcopy(texts)
release_step_anchor = "      - uses: softprops/action-gh-release@"
if extra_protected_step[workflow_paths[0]].count(release_step_anchor) != 1:
    raise AssertionError("extra-protected-step fixture anchor is not unique")
extra_protected_step[workflow_paths[0]] = extra_protected_step[
    workflow_paths[0]
].replace(
    release_step_anchor,
    """      - name: Tamper with verified release assets
        run: printf 'tampered' >> dist/release-artifacts/vmaf
"""
    + release_step_anchor,
    1,
)
expect_rejected("extra protected release step", extra_protected_step)

extra_release_asset = deepcopy(texts)
release_files_anchor = "          files: |\n"
if extra_release_asset[workflow_paths[0]].count(release_files_anchor) != 1:
    raise AssertionError("extra-release-asset fixture anchor is not unique")
extra_release_asset[workflow_paths[0]] = extra_release_asset[workflow_paths[0]].replace(
    release_files_anchor,
    "          files: |\n            dist/unverified/*\n",
    1,
)
expect_rejected("unverified extra release asset", extra_release_asset)

supply_path = workflow_paths[0]
provenance_job_anchor = "\n  provenance:\n"
if texts[supply_path].count(provenance_job_anchor) != 1:
    raise AssertionError("provenance-job fixture anchor is not unique")
provenance_start = texts[supply_path].index(provenance_job_anchor)


def mutate_native_provenance(old: str, new: str) -> dict[str, str]:
    """Replace the first `old` inside the native provenance job only."""
    mutated = deepcopy(texts)
    index = mutated[supply_path].find(old, provenance_start)
    if index < 0:
        raise AssertionError(f"provenance fixture anchor is absent: {old!r}")
    mutated[supply_path] = (
        mutated[supply_path][:index] + new + mutated[supply_path][index + len(old) :]
    )
    return mutated


# The v1.0.0-rc.2 failure: a tag-referenced third-party workflow or action.
tag_pinned = deepcopy(texts)
tag_pinned[supply_path], replacements = re.subn(
    r"actions/attest-build-provenance@[0-9a-f]{40}",
    "actions/attest-build-provenance@v4.2.2",
    tag_pinned[supply_path],
    count=1,
)
if replacements != 1:
    raise AssertionError("tag-pinned fixture mutation did not apply")
expect_rejected("tag-pinned attest action", tag_pinned)

restored_generator = mutate_native_provenance(
    "    runs-on: ubuntu-26.04\n",
    "    uses: slsa-framework/slsa-github-generator/.github/workflows/"
    "generator_generic_slsa3.yml@0123456789abcdef0123456789abcdef01234567\n"
    "    runs-on: ubuntu-26.04\n",
)
expect_rejected("restored slsa-github-generator", restored_generator)

expect_rejected(
    "provenance job outside release-publish",
    mutate_native_provenance("    environment: release-publish\n", ""),
)
expect_rejected(
    "provenance job with contents: write",
    mutate_native_provenance("      contents: read\n", "      contents: write\n"),
)
expect_rejected(
    "provenance subjects detached from the build job's digests",
    mutate_native_provenance(
        "${{ needs.collect-artifacts.outputs.hashes }}",
        "${{ needs.verify-native-artifacts.outputs.hashes }}",
    ),
)
expect_rejected(
    "provenance subjects recomputed from downloaded paths",
    mutate_native_provenance(
        "subject-checksums: ${{ steps.subjects.outputs.checksums }}",
        "subject-path: artifacts/*",
    ),
)
expect_rejected(
    "provenance bundle not checked with the consumer recipe",
    mutate_native_provenance('--source-ref "refs/tags/$RELEASE_TAG"', ""),
)

operator_path = workflow_paths[2]


def mutate(path: str, old: str, new: str) -> dict[str, str]:
    """Replace the first `old` in one workflow."""
    if old not in texts[path]:
        raise AssertionError(f"image-workflow fixture anchor is absent: {old!r}")
    return {**texts, path: texts[path].replace(old, new, 1)}


expect_rejected(
    "write scopes handed to another workflow",
    mutate(operator_path, f"uses: {IMAGE_WORKFLOW_CALL}", "uses: ./.github/workflows/other.yml"),
)
expect_rejected(
    "a called image job outside release-publish",
    mutate(IMAGE_WORKFLOW, "    environment: release-publish\n", ""),
)
expect_rejected(
    "a reusable image verified against its caller's identity",
    mutate(operator_path, "release-image.yml@${GITHUB_REF}", f"{Path(operator_path).name}@${{GITHUB_REF}}"),
)
expect_rejected(
    "a second trigger on the image workflow",
    mutate(IMAGE_WORKFLOW, "on:\n  workflow_call:\n", "on:\n  workflow_dispatch:\n  workflow_call:\n"),
)
expect_rejected(
    "a platform image built without provenance",
    mutate(IMAGE_WORKFLOW, "        uses: actions/attest-build-provenance@", "        uses: actions/other@"),
)
expect_rejected(
    "provenance for a digest the build job did not produce",
    mutate(
        IMAGE_WORKFLOW,
        "subject-digest: ${{ steps.push.outputs.digest }}",
        "subject-digest: ${{ inputs.tag }}",
    ),
)
GUARD_LINE = f"    if: {CALLER_GUARD}\n"
IMAGE_JOBS = {"build": "    name: Build (", "publish": "    name: Publish index\n"}
for image_job, job_anchor in IMAGE_JOBS.items():
    guarded = texts[IMAGE_WORKFLOW].index(GUARD_LINE, texts[IMAGE_WORKFLOW].index(job_anchor))
    for label, guard in (("no", ""), ("a status-only", "    if: always()\n")):
        opened = texts[IMAGE_WORKFLOW]
        opened = opened[:guarded] + guard + opened[guarded + len(GUARD_LINE) :]
        expect_rejected(
            f"the image job {image_job} with {label} caller check",
            {**texts, IMAGE_WORKFLOW: opened},
        )
expect_rejected(
    "a reusable image verified without its calling repository",
    mutate(operator_path, "--certificate-github-workflow-repository vidiko/vmafx", "--output text"),
)
for step_name in (
    "Sign the platform image (keyless OIDC via Sigstore)",
    "Attest the platform image's build provenance (GitHub native)",
    "Sign image (keyless OIDC via Sigstore)",
    "Attest build provenance (GitHub native)",
    "Attach SBOM via cosign attest",
):
    for condition in ("if: false", "continue-on-error: true"):
        expect_rejected(
            f"{condition} on {step_name}",
            mutate(
                IMAGE_WORKFLOW,
                f"      - name: {step_name}\n",
                f"      - name: {step_name}\n        {condition}\n",
            ),
        )
expect_rejected(
    "a closing job that ignores a failed image",
    mutate(operator_path, "needs.publish-operator.result }}", "needs.publish-server.result }}"),
)
expect_rejected(
    "a closing job that reports a failed image and passes",
    mutate(operator_path, "            exit 1\n          fi\n          if [[ \"${{ needs.publish-server", "          fi\n          if [[ \"${{ needs.publish-server"),
)
for label, planted in (
    ("a restored cache", "      - uses: actions/cache@0123456789012345678901234567890123456789\n"),
    ("a restore-only cache", "      - uses: actions/cache/restore@0123456789012345678901234567890123456789\n"),
):
    expect_rejected(
        f"{label} before the image build",
        mutate(IMAGE_WORKFLOW, "      - name: Extract Docker metadata\n", planted + "      - name: Extract Docker metadata\n"),
    )
for line in ("cache-from: type=gha,scope=x", "cache-to: type=registry,ref=x", "cache-from: |"):
    expect_rejected(
        f"{line} in the image build",
        mutate(IMAGE_WORKFLOW, "          target: ${{ inputs.target }}\n", f"          target: ${{{{ inputs.target }}}}\n          {line}\n"),
    )
expect_rejected(
    "a shared cache in the SYCL node build",
    mutate(operator_path, "          target: node-sycl\n", "          target: node-sycl\n          cache-from: type=gha\n"),
)
expect_rejected(
    "a buildx binary from a shared cache",
    mutate(IMAGE_WORKFLOW, "cache-binary: false", "cache-binary: true"),
)

for path, anchor in (
    (IMAGE_WORKFLOW, "      - name: Extract Docker metadata\n"),
    (operator_path, "      - name: Attach SBOM via cosign attest\n"),
):
    for label, planted in (
        ("setup-go with its default cache", f"      - uses: actions/setup-go@{'0' * 40}\n"),
        ("a Rust cache", f"      - uses: Swatinem/rust-cache@{'0' * 40}\n"),
        ("an unread local action", "      - uses: ./.github/actions/unread\n"),
        ("a build in a shell step", "      - run: docker buildx build --push .\n"),
        ("a registry cache in a shell step", "      - run: tool --cache-from type=registry,ref=x\n"),
    ):
        expect_rejected(f"{label} in {path}", mutate(path, anchor, planted + anchor))
CHECK_STEP = "      - name: Check results\n"
CHECK_JOB = "    name: Images published\n"
for label, anchor, replacement in (
    ("a skipped result check", CHECK_STEP, CHECK_STEP + "        if: false\n"),
    ("a tolerated result check", CHECK_STEP, CHECK_STEP + "        continue-on-error: true\n"),
    ("a result check in a tolerant shell", CHECK_STEP, CHECK_STEP + "        shell: 'true {0}'\n"),
    ("a result job that tolerates failure", CHECK_JOB, CHECK_JOB + "    continue-on-error: true\n"),
    ("a result job skipped after a failure", CHECK_JOB + "    if: always() && ", CHECK_JOB + "    if: "),
):
    expect_rejected(label, mutate(operator_path, anchor, replacement))
LICENCE_ACTION = ".github/actions/image-licence-artifacts/action.yml"
SOURCE_TARGET = "        target: ${{ inputs.source-target }}\n"
expect_rejected(
    "a shared cache in the action that builds the source image",
    mutate(LICENCE_ACTION, SOURCE_TARGET, SOURCE_TARGET + "        cache-from: type=gha\n"),
)

print("PASS: every publication write is environment-bound")
print("PASS: every release workflow action is pinned to a full commit SHA")
print("PASS: provenance is attested behind release-publish, attached by the release writer")
print("PASS: container signatures require the exact identity of the signing run")
PY
