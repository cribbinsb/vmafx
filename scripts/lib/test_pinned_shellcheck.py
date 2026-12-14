# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Verify the ShellCheck pin and version output contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.lib import pinned_shellcheck


def write_pin_config(tmp_path: Path, repo: str, rev: str) -> Path:
    """Write a one-entry pre-commit config."""
    config = tmp_path / ".pre-commit-config.yaml"
    config.write_text(f"repos:\n  - repo: {repo}\n    rev: {rev}\n", encoding="utf-8")
    return config


def test_pin_config(tmp_path: Path) -> None:
    """The package revision yields a three-component binary version."""
    config = write_pin_config(tmp_path, pinned_shellcheck.SHELLCHECK_REPO, "v0.11.0.1")
    assert pinned_shellcheck.read_pin(config) == ("0.11.0", "0.11.0.1")


def test_revision_requires_four_components(tmp_path: Path) -> None:
    """A binary version alone is not a valid shellcheck-py revision."""
    config = write_pin_config(tmp_path, pinned_shellcheck.SHELLCHECK_REPO, "v0.11.0")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="invalid rev"):
        pinned_shellcheck.read_pin(config)


def test_pin_requires_the_exact_repo(tmp_path: Path) -> None:
    """A different repo with a matching revision does not provide the pin."""
    config = write_pin_config(tmp_path, "https://example.invalid/shellcheck-py", "v0.11.0.1")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="missing repo"):
        pinned_shellcheck.read_pin(config)


def test_unparseable_version_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Malformed version output fails with the selected path and installation fix."""
    fake = tmp_path / "shellcheck"
    fake.write_text("#!/bin/sh\necho 'version: unknown'\n", encoding="utf-8")
    fake.chmod(0o700)
    monkeypatch.setenv("SHELLCHECK_BIN", str(fake))
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="unparseable") as caught:
        pinned_shellcheck.resolve_shellcheck()
    message = str(caught.value)
    assert str(fake) in message
    assert "0.11.0" in message
    assert "pip install shellcheck-py==0.11.0.1" in message


ALLOWLISTED_SHAPES = (
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: 'v0.11.0.1'\n",
    f'repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: "v0.11.0.1"\n',
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: v0.11.0.1 # pinned\n",
    f'repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO} # hook\n    rev: "v0.11.0.1"  # pinned\n',
    f"repos:\r\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\r\n    rev: v0.11.0.1\r\n",
    (
        "repos:\n"
        "  - repo: https://github.com/pre-commit/pre-commit-hooks\n"
        "    rev: v6.0.0\n"
        f"  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n"
        "    hooks:\n"
        "      - id: shellcheck\n"
        "    rev: v0.11.0.1\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: demo\n"
    ),
)

REFUSED_SHAPES = (
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: 0.11.0.1\n",
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: v0.11.0.1.2\n",
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: 'v0.11.0.1\"\n",
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: v0.11.0.1#comment\n",
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev:\n",
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: |\n      v0.11.0.1\n",
    f'repos:\n  - repo: "{pinned_shellcheck.SHELLCHECK_REPO}"\n    rev: v0.11.0.1\n',
    f"repos:\n  - {{repo: {pinned_shellcheck.SHELLCHECK_REPO}, rev: v0.11.0.1}}\n",
    (
        "repos:\n"
        f"  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n"
        "    repo: https://example.invalid/override\n"
        "    rev: v0.11.0.1\n"
    ),
    f"repos:\n\t- repo: {pinned_shellcheck.SHELLCHECK_REPO}\n\t  rev: v0.11.0.1\n",
    f"- repo: {pinned_shellcheck.SHELLCHECK_REPO}\n  rev: v0.11.0.1\n",
    f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    rev: v0.11.0.1\nrepos:\n",
)

OVERSIZED_CONFIG = "#\n" * (pinned_shellcheck.MAX_CONFIG_LINES + 1)


def test_pin_accepts_allowlisted_shapes(tmp_path: Path) -> None:
    """Positive and boundary: optional quotes, trailing comments, CRLF and sibling hooks parse."""
    for index, body in enumerate(ALLOWLISTED_SHAPES):
        config = tmp_path / f"allow-{index}.yaml"
        config.write_text(body, encoding="utf-8")
        assert pinned_shellcheck.read_pin(config) == ("0.11.0", "0.11.0.1")


def test_pin_refuses_duplicate_repo(tmp_path: Path) -> None:
    """Negative: listing the ShellCheck repository twice fails closed."""
    config = tmp_path / ".pre-commit-config.yaml"
    config.write_text(
        f"repos:\n"
        f"  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n"
        f"    rev: v0.11.0.1\n"
        f"  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n"
        f"    rev: v0.11.0.1\n",
        encoding="utf-8",
    )
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="duplicate repo"):
        pinned_shellcheck.read_pin(config)


def test_pin_refuses_missing_rev(tmp_path: Path) -> None:
    """Negative: a ShellCheck repo block without rev fails closed."""
    cases = (
        f"repos:\n  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n    hooks:\n      - id: shellcheck\n",
        (
            "repos:\n"
            f"  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n"
            "    hooks:\n"
            "      - id: shellcheck\n"
            "  - repo: https://github.com/pre-commit/pre-commit-hooks\n"
            "    rev: v6.0.0\n"
        ),
    )
    for index, body in enumerate(cases):
        config = tmp_path / f"no-rev-{index}.yaml"
        config.write_text(body, encoding="utf-8")
        with pytest.raises(pinned_shellcheck.ShellCheckError, match="missing rev"):
            pinned_shellcheck.read_pin(config)


def test_pin_refuses_duplicate_rev(tmp_path: Path) -> None:
    """Negative: two rev lines in the ShellCheck repo block fail closed."""
    config = tmp_path / ".pre-commit-config.yaml"
    config.write_text(
        f"repos:\n"
        f"  - repo: {pinned_shellcheck.SHELLCHECK_REPO}\n"
        f"    rev: v0.11.0.1\n"
        f"    rev: v0.11.0.2\n",
        encoding="utf-8",
    )
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="duplicate rev"):
        pinned_shellcheck.read_pin(config)


def test_pin_refuses_other_shapes(tmp_path: Path) -> None:
    """Negative and boundary: value and block shapes outside the allow-list fail closed."""
    for index, body in enumerate(REFUSED_SHAPES):
        config = tmp_path / f"bad-{index}.yaml"
        config.write_text(body, encoding="utf-8")
        with pytest.raises(pinned_shellcheck.ShellCheckError):
            pinned_shellcheck.read_pin(config)


def test_pin_refuses_missing_or_oversized_file(tmp_path: Path) -> None:
    """Negative and boundary: missing files and configs past MAX_CONFIG_LINES fail closed."""
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="cannot read"):
        pinned_shellcheck.read_pin(tmp_path / "missing.yaml")
    oversized = tmp_path / ".pre-commit-config.yaml"
    oversized.write_text(OVERSIZED_CONFIG, encoding="utf-8")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match="exceeds"):
        pinned_shellcheck.read_pin(oversized)


def test_parse_pin_text_shapes_and_line_cap() -> None:
    """Positive, negative and boundary: parse_pin validates text directly with source labels."""
    for body in ALLOWLISTED_SHAPES:
        assert pinned_shellcheck.parse_pin(body, "synthetic.yaml") == ("0.11.0", "0.11.0.1")
    for body in REFUSED_SHAPES:
        with pytest.raises(pinned_shellcheck.ShellCheckError, match=r"^synthetic\.yaml: "):
            pinned_shellcheck.parse_pin(body, "synthetic.yaml")
    tail = ALLOWLISTED_SHAPES[0]
    padding_lines = pinned_shellcheck.MAX_CONFIG_LINES - len(tail.split("\n"))
    at_cap = "#\n" * padding_lines + tail
    assert len(at_cap.split("\n")) == pinned_shellcheck.MAX_CONFIG_LINES
    assert pinned_shellcheck.parse_pin(at_cap, "synthetic.yaml") == ("0.11.0", "0.11.0.1")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match=r"^synthetic\.yaml: exceeds "):
        pinned_shellcheck.parse_pin(at_cap + "#\n", "synthetic.yaml")
    with pytest.raises(pinned_shellcheck.ShellCheckError, match=r"^synthetic\.yaml: exceeds "):
        pinned_shellcheck.parse_pin(OVERSIZED_CONFIG, "synthetic.yaml")


def test_real_config_matches_yaml_safe_load() -> None:
    """Positive: the allow-list reader and yaml.safe_load read the same rev from .pre-commit-config.yaml."""
    yaml = pytest.importorskip("yaml", reason="PyYAML is not installed in this Python environment")
    binary_version, package_version = pinned_shellcheck.read_pin(pinned_shellcheck.CONFIG)
    loaded = yaml.safe_load(pinned_shellcheck.CONFIG.read_text(encoding="utf-8"))
    revs = [
        repo["rev"]
        for repo in loaded["repos"]
        if repo.get("repo") == pinned_shellcheck.SHELLCHECK_REPO
    ]
    assert revs == [f"v{package_version}"]
    assert binary_version == package_version.rsplit(".", 1)[0]
