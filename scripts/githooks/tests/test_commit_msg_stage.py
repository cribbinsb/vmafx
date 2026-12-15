# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Pin the commit-msg inventory and preserve the other configured stages.

The squash judge runs `git hook run commit-msg` in a depth-1 clone, so putting
a history check in that stage prevents it from validating the message. The
offline manifest snapshot is keyed by repository, revision and hook id.
A revision bump requires recording the new manifest's `stages`.
"""

from __future__ import annotations

import copy
import unittest
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]
from pre_commit.clientlib import LOCAL, STAGES, load_config
from pre_commit.constants import DEFAULT
from pre_commit.repository import _hook

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / ".pre-commit-config.yaml"

# conventional-pre-commit validates the message and dco-sign-off-commit-msg
# checks its sign-off; both run only at commit-msg. The other four receive the
# message file as their file argument at commit-msg and check it like any
# staged text file.
COMMIT_MSG_ONLY = frozenset({"conventional-pre-commit", "dco-sign-off-commit-msg"})
MESSAGE_HOOKS = COMMIT_MSG_ONLY | frozenset(
    {
        "check-merge-conflict",
        "mixed-line-ending",
        "detect-private-key",
        "check-old-org-refs",
    }
)

# History checks that need the full history and must stay off commit-msg.
HISTORY_HOOKS = ("check-adr-status-drift", "check-source-adr-citations")
DRIFT_HOOK = "check-adr-status-drift"

MAX_REPOS = 500
MAX_HOOKS = 500
MAX_MAPPING_KEYS = 10_000
MERGE_TAG = "tag:yaml.org,2002:merge"
DEFAULT_STAGES = ("pre-commit", "pre-push", "manual")
HookStages = tuple[str, str, tuple[str, ...]]

PRE_COMMIT_HOOKS = "https://github.com/pre-commit/pre-commit-hooks"
CLANG_FORMAT = "https://github.com/pre-commit/mirrors-clang-format"
SHFMT = "https://github.com/scop/pre-commit-shfmt"
CONVENTIONAL = "https://github.com/compilerla/conventional-pre-commit"
# Stages from each revision's .pre-commit-hooks.yaml.
REMOTE_MANIFEST_STAGES: dict[tuple[str, str, str], tuple[str, ...]] = {
    (PRE_COMMIT_HOOKS, "v6.0.0", "check-added-large-files"): ("pre-commit", "pre-push", "manual"),
    (PRE_COMMIT_HOOKS, "v6.0.0", "end-of-file-fixer"): ("pre-commit", "pre-push", "manual"),
    (PRE_COMMIT_HOOKS, "v6.0.0", "trailing-whitespace"): ("pre-commit", "pre-push", "manual"),
    (PRE_COMMIT_HOOKS, "v6.0.0", "check-merge-conflict"): (),
    (PRE_COMMIT_HOOKS, "v6.0.0", "check-yaml"): (),
    (PRE_COMMIT_HOOKS, "v6.0.0", "check-json"): (),
    (PRE_COMMIT_HOOKS, "v6.0.0", "check-toml"): (),
    (PRE_COMMIT_HOOKS, "v6.0.0", "mixed-line-ending"): (),
    (PRE_COMMIT_HOOKS, "v6.0.0", "detect-private-key"): (),
    (PRE_COMMIT_HOOKS, "v6.0.0", "forbid-new-submodules"): (),
    (CLANG_FORMAT, "v23.1.3", "clang-format"): (),
    ("https://github.com/psf/black", "26.10.1", "black"): (),
    ("https://github.com/astral-sh/ruff-pre-commit", "v0.17.6", "ruff-check"): (),
    (SHFMT, "v3.13.1-1", "shfmt-src"): ("pre-commit", "pre-merge-commit", "pre-push", "manual"),
    ("https://github.com/shellcheck-py/shellcheck-py", "v0.11.0.1", "shellcheck"): (),
    ("https://github.com/DavidAnson/markdownlint-cli2", "v0.24.2", "markdownlint-cli2"): (),
    ("https://github.com/rhysd/actionlint", "v1.7.12", "actionlint"): (),
    ("https://github.com/python-jsonschema/check-jsonschema", "0.39.0", "check-github-actions"): (),
    ("https://github.com/gitleaks/gitleaks", "v8.30.1", "gitleaks"): (),
    (CONVENTIONAL, "v4.5.0", "conventional-pre-commit"): ("commit-msg",),
}


def manifest_stages(repository: str, revision: str, hook_id: str) -> tuple[str, ...]:
    """Require a snapshot entry for the configured revision of each remote hook."""
    if repository == LOCAL:
        return ()
    try:
        return REMOTE_MANIFEST_STAGES[repository, revision, hook_id]
    except KeyError as exc:
        raise AssertionError(
            f"read the manifest stages for {repository} revision {revision} hook {hook_id}"
        ) from exc


def effective_stages(config: dict[str, Any]) -> list[HookStages]:
    """Return the stages for each hook in configuration order."""
    root_config = {**config, "default_stages": config.get("default_stages", STAGES)}
    repos = config["repos"]
    if len(repos) > MAX_REPOS:
        raise AssertionError(f"stage inventory exceeds {MAX_REPOS} repositories")
    # _hook also resolves language settings. Use an environment-free language
    # for the stage-only inputs, so the v4.7.0 merge needs no hook installation.
    stage_only = {
        "language": "unsupported",
        "language_version": DEFAULT,
        "additional_dependencies": [],
    }
    entries: list[HookStages] = []
    for repo in repos:
        repository, hooks = repo["repo"], repo["hooks"]
        revision = repo.get("rev", "")
        if len(hooks) > MAX_HOOKS:
            raise AssertionError(f"stage inventory for {repository} exceeds {MAX_HOOKS} hooks")
        for hook in hooks:
            hook_id = hook["id"]
            manifest = {**stage_only, "stages": manifest_stages(repository, revision, hook_id)}
            override = {"stages": hook["stages"]} if "stages" in hook else {}
            merged = _hook(manifest, override, root_config=root_config)
            entries.append((repository, hook_id, tuple(merged["stages"])))
    return entries


def stage_hooks(entries: list[HookStages], stage: str) -> list[tuple[str, str]]:
    """Return the repository and id of each hook at the given stage."""
    return [(repo, hook_id) for repo, hook_id, stages in entries if stage in stages]


def _construct_unique_mapping(loader: Any, node: Any) -> dict[Any, Any]:
    """Construct one YAML mapping, refusing a scalar key repeated in it."""
    if len(node.value) > MAX_MAPPING_KEYS:
        raise ValueError(f"YAML mapping exceeds {MAX_MAPPING_KEYS} keys")
    seen: set[object] = set()
    for key_node, _ in node.value:
        if not isinstance(key_node, yaml.ScalarNode) or key_node.tag == MERGE_TAG:
            continue
        key = loader.construct_object(key_node, deep=False)
        if key in seen:
            line = int(key_node.start_mark.line) + 1
            raise ValueError(f"duplicate YAML mapping key {key!r} at line {line}")
        seen.add(key)
    mapping: dict[Any, Any] = loader.construct_mapping(node)
    return mapping


UNIQUE_KEY_LOADER: Any = type("UniqueKeyLoader", (yaml.SafeLoader,), {})
UNIQUE_KEY_LOADER.add_constructor("tag:yaml.org,2002:map", _construct_unique_mapping)


def load_unique_yaml_mapping(text: str) -> dict[str, Any]:
    """Parse a YAML mapping document, refusing a repeated key at any depth."""
    loader = UNIQUE_KEY_LOADER(text)
    try:
        loaded = loader.get_single_data()
    finally:
        loader.dispose()
    if not isinstance(loaded, dict):
        raise TypeError("top-level YAML document must be a mapping")
    return loaded


def find_hook(config: dict[str, Any], hook_id: str) -> dict[str, Any]:
    """Return the first hook mapping with the given id."""
    for repo in config["repos"][:MAX_REPOS]:
        for hook in repo["hooks"][:MAX_HOOKS]:
            if hook["id"] == hook_id:
                found: dict[str, Any] = hook
                return found
    raise KeyError(hook_id)


class CommitMsgStageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config: dict[str, Any] = load_config(str(CONFIG))

    def test_default_stages_leave_out_commit_msg(self) -> None:
        self.assertEqual(self.config["default_stages"], list(DEFAULT_STAGES))

    def test_only_message_hooks_run_at_commit_msg(self) -> None:
        hooks = stage_hooks(effective_stages(self.config), "commit-msg")
        self.assertCountEqual([hook_id for _, hook_id in hooks], MESSAGE_HOOKS)

    def test_history_hooks_stay_off_commit_msg(self) -> None:
        entries = effective_stages(self.config)
        commit_msg = [hook_id for _, hook_id in stage_hooks(entries, "commit-msg")]
        pre_commit = [hook_id for _, hook_id in stage_hooks(entries, "pre-commit")]
        for hook_id in HISTORY_HOOKS:
            with self.subTest(hook=hook_id):
                self.assertNotIn(hook_id, commit_msg)
                self.assertIn(hook_id, pre_commit)

    def test_message_hooks_keep_their_other_stages(self) -> None:
        entries = effective_stages(self.config)
        for stage in DEFAULT_STAGES:
            with self.subTest(stage=stage):
                ids = {hook_id for _, hook_id in stage_hooks(entries, stage)}
                self.assertLessEqual(MESSAGE_HOOKS - COMMIT_MSG_ONLY, ids)

    def test_stage_inventories_preserve_manifest_stages_and_duplicate_entries(self) -> None:
        """Dropping the project default preserves the three regular stage inventories."""
        config = dict(self.config)
        del config["default_stages"]
        baseline = effective_stages(config)
        entries = effective_stages(self.config)
        for stage in DEFAULT_STAGES:
            with self.subTest(stage=stage):
                hooks = stage_hooks(entries, stage)
                self.assertCountEqual(hooks, stage_hooks(baseline, stage))
                self.assertEqual(hooks.count((CLANG_FORMAT, "clang-format")), 2)
        with self.subTest(stage="pre-merge-commit"):
            self.assertIn(
                (SHFMT, "shfmt-src"),
                stage_hooks(entries, "pre-merge-commit"),
            )

    def test_new_remote_hook_requires_manifest_stages(self) -> None:
        """An unrecorded remote hook forces a manifest read before updating the snapshot."""
        repos = [{"repo": PRE_COMMIT_HOOKS, "rev": "v6.0.0", "hooks": [{"id": "new-remote-hook"}]}]
        config = {**self.config, "repos": repos}
        with self.assertRaisesRegex(AssertionError, "new-remote-hook"):
            effective_stages(config)

    def test_new_remote_revision_requires_manifest_stages(self) -> None:
        """A revision bump requires a snapshot for the newly pinned manifest."""
        revision = "v99.0.0"
        hook_id = "check-merge-conflict"
        repos = [{"repo": PRE_COMMIT_HOOKS, "rev": revision, "hooks": [{"id": hook_id}]}]
        config = {**self.config, "repos": repos}
        with self.assertRaises(AssertionError) as error:
            effective_stages(config)
        message = str(error.exception)
        self.assertIn(PRE_COMMIT_HOOKS, message)
        self.assertIn(revision, message)
        self.assertIn(hook_id, message)

    def test_without_default_stages_every_stage_less_hook_runs_at_commit_msg(self) -> None:
        """Hooks with neither source of stages fall back to all stages."""
        config = dict(self.config)
        del config["default_stages"]
        hooks = [hook_id for _, hook_id in stage_hooks(effective_stages(config), "commit-msg")]
        for hook_id in HISTORY_HOOKS:
            self.assertIn(hook_id, hooks)
        self.assertNotIn("check-added-large-files", hooks)
        self.assertGreater(len(hooks), len(MESSAGE_HOOKS))

    def test_one_stage_less_always_run_hook_moved_to_commit_msg(self) -> None:
        """Boundary: one stage-less always_run hook moved to commit-msg is the only addition."""
        config = copy.deepcopy(self.config)
        drift = find_hook(config, DRIFT_HOOK)
        self.assertEqual(drift["stages"], [])
        self.assertIs(drift["always_run"], True)
        drift["stages"] = ["commit-msg"]
        hooks = stage_hooks(effective_stages(config), "commit-msg")
        self.assertCountEqual([hook_id for _, hook_id in hooks], [*MESSAGE_HOOKS, DRIFT_HOOK])
        minimal = {
            **self.config,
            "repos": [
                {
                    "repo": CONVENTIONAL,
                    "rev": "v4.5.0",
                    "hooks": [{"id": "conventional-pre-commit"}],
                },
                {"repo": LOCAL, "hooks": [{"id": DRIFT_HOOK, "always_run": True}]},
            ],
        }
        entries = effective_stages(minimal)
        self.assertEqual(
            stage_hooks(entries, "commit-msg"), [(CONVENTIONAL, "conventional-pre-commit")]
        )
        self.assertEqual(stage_hooks(entries, "pre-commit"), [(LOCAL, DRIFT_HOOK)])

    def test_strict_loader_refuses_duplicate_mapping_keys(self) -> None:
        """The shipped config has no repeated key; a repeated key fails at any depth."""
        with self.subTest(case="positive"):
            text = CONFIG.read_text(encoding="utf-8")
            self.assertEqual(load_unique_yaml_mapping(text), yaml.safe_load(text))
        with self.subTest(case="negative top level"):
            top = "default_stages: [pre-commit]\ndefault_stages: [pre-push]\n"
            with self.assertRaisesRegex(
                ValueError, r"duplicate YAML mapping key 'default_stages' at line 2"
            ):
                load_unique_yaml_mapping(top)
        with self.subTest(case="negative nested"):
            nested = (
                "repos:\n"
                "  - repo: local\n"
                "    hooks:\n"
                "      - id: demo\n"
                "        stages: [pre-commit]\n"
                '        "stages": [commit-msg]\n'
            )
            with self.assertRaisesRegex(
                ValueError, r"duplicate YAML mapping key 'stages' at line 6"
            ):
                load_unique_yaml_mapping(nested)
        with self.subTest(case="boundary merge key"):
            merged = (
                "base: &base\n  stages: [pre-commit]\nhook:\n  <<: *base\n  stages: [commit-msg]\n"
            )
            self.assertEqual(load_unique_yaml_mapping(merged)["hook"]["stages"], ["commit-msg"])
        with self.subTest(case="boundary non-mapping"):
            with self.assertRaisesRegex(TypeError, r"top-level YAML document must be a mapping"):
                load_unique_yaml_mapping("- item\n")


if __name__ == "__main__":
    unittest.main()
