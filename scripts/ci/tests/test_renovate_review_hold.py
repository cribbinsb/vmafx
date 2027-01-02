#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Reviewed Renovate rules carry manual-review, and no part of the config sets hold.

The catch-all minor/patch rule is the one exception to manual-review: its mergeable
addLabels would also mark updates that later rules explicitly automerge. The label
hold stops every landing tool, so a config that sets it parks each dependency pull
request until a person takes the label off.
"""

from __future__ import annotations

import copy
import json
import re
import sys
import unittest
from pathlib import Path
from typing import Any, ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.lib.renovate_regex import to_python

ROOT = Path(__file__).resolve().parents[3]
REVIEW = "manual-review"
STOP = "hold"
GLOB_METACHARACTERS = frozenset("*?[]{}()\\")
DIMENSIONS = (
    "matchManagers",
    "matchUpdateTypes",
    "matchPackageNames",
    "matchDepNames",
    "matchDatasources",
    "matchFileNames",
    "matchDepTypes",
    "matchCurrentValue",
)
# Renovate's package-rules migration rewrites these legacy selector keys to match*/exclude* names.
LEGACY_SELECTORS = frozenset(
    {
        "packageNames",
        "packagePatterns",
        "packagePrefixes",
        "excludePackageNames",
        "excludePackagePatterns",
        "excludePackagePrefixes",
        "depTypeList",
        "managers",
        "datasources",
        "updateTypes",
        "baseBranchList",
        "sourceUrlPrefixes",
        "paths",
        "languages",
        "fileMatch",
    }
)
# Inline flag groups such as (?i), (?-i:...), or (?s:...), excluding (?P<name>) and (?P=name).
INLINE_FLAG_GROUP = re.compile(r"(?:^|[^\\])(?:\\\\)*\(\?(?!P[<=])[A-Za-z-]")
# Renovate's applyPackageRules rewrites datasource, depName, or packageName in place when a
# matching rule sets one of these keys, so later rules match against the rewritten value.
OVERRIDE_KEYS = ("overrideDatasource", "overrideDepName", "overridePackageName")
# Pin independently of packageRules so deletion or disabling cannot erase the expectation.
REQUIRED_REVIEW_RULES = {
    "CI Node.js",
    "Cargo deps (major)",
    "GitHub Actions (major)",
    "Go deps (major)",
    "Intel NEO compute stack (matched set)",
    "OpenSSF Scorecard action (gate identity)",
    "Python (minor)",
    "ROCm (hip runtime)",
    "Renovate self-hosted action",
    "Rust toolchain",
    "dev-image pinned deps",
    "numpy (all managers)",
    "uv (lock generator, all managers)",
    "CUDA toolkit (coordinated pin)",
    "OpenTelemetry collector (all pins)",
    "Propose the latest Monday at least seven days old as Ubuntu archive date; image rebuild "
    "and manual review required (ADR-3541).",
}
Rule = dict[str, Any]


def values(value: str | list[str]) -> list[str]:
    """Normalize the scalar matchCurrentValue form to a value list."""
    return [value] if isinstance(value, str) else value


def regex_body(value: str) -> str | None:
    """Extract the body of Renovate's slash-delimited regex, or None if not a regex."""
    if not value.startswith("/") or not value.endswith(("/", "/i")):
        return None
    body = value[1:]
    if body.endswith("/i"):
        return body[:-2]
    if body.endswith("/"):
        return body[:-1]
    return body


# https://docs.renovatebot.com/configuration-options/#packagerulesmatchpackagenames
# https://docs.renovatebot.com/string-pattern-matching/ (regex flags and case-insensitive globs)
def regex(value: str) -> re.Pattern[str] | None:
    """Compile Renovate's slash-delimited regex, including its optional i flag."""
    body = regex_body(value)
    if body is None:
        return None
    flags = re.IGNORECASE if value.endswith("i") else 0
    try:
        return re.compile(to_python(body), flags)
    except re.error:
        return None


def has_inline_flags(body: str) -> bool:
    """Return True when a regex body carries an inline flag group such as (?i) or (?-i:...)."""
    return INLINE_FLAG_GROUP.search(body) is not None


def concrete(value: str) -> bool:
    """Only exact positive strings can prove coverage by a later rule."""
    return (
        not value.startswith("!")
        and regex_body(value) is None
        and not any(char in GLOB_METACHARACTERS for char in value)
    )


def matches(pattern: str, value: str) -> bool:
    """Prove a concrete value belongs to an exact string or a regex."""
    if pattern.startswith("!"):
        return False
    expression = regex(pattern)
    if expression is not None:
        return (
            not has_inline_flags(expression.pattern)
            and bool(expression.search(value))
            and (bool(expression.flags & re.IGNORECASE) or value.lower() == value.upper())
        )
    return concrete(pattern) and pattern.casefold() == value.casefold()


def pair_overlap(left: str, right: str) -> bool:
    """Unknown pattern intersections conservatively count as overlapping."""
    if concrete(left) and concrete(right):
        return left.casefold() == right.casefold()
    # Bounded by the two (left, right) orderings.
    for pattern, value in ((left, right), (right, left)):
        expression = regex(pattern)
        if concrete(value) and expression is not None and not has_inline_flags(expression.pattern):
            if expression.search(value):
                return True
            if expression.flags & re.IGNORECASE or value.lower() == value.upper():
                return False
            # A literal anchored prefix rules out every spelling with a different prefix.
            prefix = re.fullmatch(r"\^([A-Za-z0-9]+)", expression.pattern)
            return prefix is None or value.casefold().startswith(prefix[1].casefold())
    return True


def may_overlap(a: list[str], b: list[str]) -> bool:
    """At least one pair can match within this dimension."""
    return any(pair_overlap(left, right) for left in a for right in b)


def dimension_overlap(key: str, a: list[str], b: list[str]) -> bool:
    # https://docs.renovatebot.com/configuration-options/#packagerulesmatchdeptypes
    # https://docs.renovatebot.com/configuration-options/#packagerulesmatchfilenames
    # An update may carry multiple dep types or involve both a manifest and a lock file.
    if key in ("matchFileNames", "matchDepTypes"):
        return True
    # https://docs.renovatebot.com/configuration-options/#packagerulesmatchupdatetypes
    # A bump can match both "bump" and its ordinary update type.
    if key == "matchUpdateTypes" and (may_overlap(a, ["bump"]) or may_overlap(b, ["bump"])):
        return True
    return may_overlap(a, b)


def co_match(r1: Rule, r2: Rule) -> bool:
    """A single disjoint dimension suffices to rule out a shared update."""
    return all(
        dimension_overlap(key, values(r1[key]), values(r2[key]))
        for key in DIMENSIONS
        if key in r1 and key in r2
    )


def unsupported_selectors(rule: Rule) -> list[str]:
    """List unmodeled match*/exclude* or legacy Renovate selector keys present on rule."""
    return [
        key
        for key in rule
        if (key.startswith(("match", "exclude")) and key not in DIMENSIONS)
        or key in LEGACY_SELECTORS
    ]


def unsupported_overrides(rule: Rule) -> list[str]:
    return [key for key in rule if key in OVERRIDE_KEYS]


def dimension_covers(patterns: list[str], reviewed: list[str]) -> bool:
    for value in reviewed:
        if not concrete(value) or not any(matches(p, value) for p in patterns):
            return False
        if any(pair_overlap(p[1:], value) for p in patterns if p.startswith("!")):
            return False
    return True


def covers(k: Rule, r: Rule) -> bool:
    """Prove every selector on k covers the reviewed rule r."""
    return (
        not unsupported_selectors(k)
        and not unsupported_overrides(k)
        and all(
            key in r and dimension_covers(values(k[key]), values(r[key]))
            for key in DIMENSIONS
            if key in k
        )
    )


State = tuple[bool, bool]


def initial_state(config: Rule) -> State:
    return config.get("enabled") is not False, config.get("automerge") is True


def apply_rule(state: State, rule: Rule) -> State:
    enabled, automerge = state
    if isinstance(rule.get("enabled"), bool):
        enabled = rule["enabled"]
    if isinstance(rule.get("automerge"), bool):
        automerge = rule["automerge"]
    return enabled, automerge


def outcomes(rules: list[Rule], i: int, initial: State = (True, False)) -> set[State]:
    """Trace reachable (enabled, automerge) states across matching rules in order."""
    target = rules[i]
    states = {initial}
    for k, other in enumerate(rules):
        if k == i or covers(other, target):
            states = {apply_rule(state, other) for state in states}
        elif co_match(target, other):
            states = states | {apply_rule(state, other) for state in states}
    return states


def is_active(states: set[State]) -> bool:
    return any(enabled for enabled, _ in states)


def leaks(rules: list[Rule], i: int, initial: State = (True, False)) -> bool:
    """An enabled automerged state remains reachable after all matching rules."""
    return (True, True) in outcomes(rules, i, initial)


def name(rule: Rule, index: int) -> str:
    """Use the human-readable group, description, or position in diagnostics."""
    return str(rule.get("groupName", rule.get("description", index)))


def unmodeled_findings(rule: Rule, label: str) -> list[str]:
    errors = [f"unsupported override {key} on {label}" for key in unsupported_overrides(rule)]
    if "automerge" in rule:
        errors.extend(
            f"unsupported selector {key} on {label}" for key in unsupported_selectors(rule)
        )
    return errors


def has_label(labels: list[str] | str, wanted: str) -> bool:
    """Match a label in a Renovate label list or bare string, without case or outer spaces."""
    items = [labels] if isinstance(labels, str) else labels
    return any(isinstance(item, str) and item.strip().casefold() == wanted for item in items)


def config_blocks(config: Rule) -> list[tuple[str, Rule]]:
    """Name every object in the config; Renovate accepts label keys in nested ones too."""
    blocks: list[tuple[str, Rule]] = []
    pending: list[tuple[str, Any]] = [("", config)]
    # Bounded by the objects and lists of one parsed JSON file, which has no cycles.
    while pending:
        path, value = pending.pop()
        if isinstance(value, dict):
            blocks.append((path or "top level", value))
            prefix = f"{path}." if path else ""
            pending.extend((f"{prefix}{key}", item) for key, item in value.items())
        elif isinstance(value, list):
            rules = path == "packageRules"
            pending.extend(
                (name(item, i) if rules else f"{path}[{i}]", item) for i, item in enumerate(value)
            )
    return blocks


def stop_label_findings(config: Rule) -> list[str]:
    """Name every place of the config that sets the label hold."""
    return [
        f"stop label hold in {key} of {place}"
        for place, block in config_blocks(config)
        for key in ("labels", "addLabels")
        if has_label(block.get(key, []), STOP)
    ]


def rule_findings(rules: list[Rule], i: int, initial: State = (True, False)) -> list[str]:
    """Report review-label policy and selector modeling errors for rules[i]."""
    rule = rules[i]
    label = name(rule, i)
    reviewed = rule.get("automerge") is False
    errors = unmodeled_findings(rule, label)
    # https://docs.renovatebot.com/configuration-options/#labels replaces earlier labels.
    # https://docs.renovatebot.com/configuration-options/#addlabels accumulates across rules.
    added = has_label(rule.get("addLabels", []), REVIEW)
    marked = added or has_label(rule.get("labels", []), REVIEW)
    if marked and not reviewed:
        errors.append(f"manual-review outside a reviewed rule: {label}")
    states = outcomes(rules, i, initial)
    leaking = (True, True) in states
    if reviewed and (True, False) in states and not leaking and not added:
        errors.append(f"reviewed rule {label} lacks addLabels manual-review")
    if marked and leaking:
        errors.append(f"manual-review on {label} reaches an automerged update")
    return errors


def policy_findings(config: Rule) -> list[str]:
    """Check top-level and per-rule label placement and selector coverage."""
    errors = [
        f"manual-review in top-level {key}"
        for key in ("labels", "addLabels")
        if has_label(config.get(key, []), REVIEW)
    ]
    initial = initial_state(config)
    rules = config["packageRules"]
    # Bounded by len(config["packageRules"]).
    for i in range(len(rules)):
        errors.extend(rule_findings(rules, i, initial))
    return errors


def findings(config: Rule) -> list[str]:
    """Check label policy and the repository's inventory of reviewed rules."""
    initial = initial_state(config)
    rules = config["packageRules"]
    marked = {
        name(rule, i)
        for i, rule in enumerate(rules)
        if rule.get("automerge") is False
        and has_label(rule.get("addLabels", []), REVIEW)
        and is_active(outcomes(rules, i, initial))
    }
    errors = stop_label_findings(config) + policy_findings(config)
    errors.extend(
        f"missing reviewed rule: {label}" for label in sorted(REQUIRED_REVIEW_RULES - marked)
    )
    errors.extend(
        f"unexpected reviewed rule: {label}" for label in sorted(marked - REQUIRED_REVIEW_RULES)
    )
    return errors


def leak_exempt(config: dict[str, Any]) -> list[str]:
    """Name active reviewed rules where adding manual-review would reach automerge."""
    initial = initial_state(config)
    rules = config["packageRules"]
    return [
        name(rule, i)
        for i, rule in enumerate(rules)
        if rule.get("automerge") is False and leaks(rules, i, initial)
    ]


class ReviewedRulesCarryReviewLabel(unittest.TestCase):
    config: ClassVar[dict[str, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))

    def test_checked_in_rules(self) -> None:
        self.assertEqual(findings(self.config), [])

    def test_stop_label_fails_wherever_it_is_set(self) -> None:
        for key in ("labels", "addLabels"):
            for value in ("hold", "Hold", " hold", "hold "):
                top = {**copy.deepcopy(self.config), key: [value]}
                self.assertIn(f"stop label hold in {key} of top level", findings(top))

                alerts = copy.deepcopy(self.config)
                alerts["vulnerabilityAlerts"][key] = [value]
                self.assertIn(f"stop label hold in {key} of vulnerabilityAlerts", findings(alerts))

                for i, rule in enumerate(self.config["packageRules"]):
                    label = name(rule, i)
                    with self.subTest(rule=label, key=key, value=value):
                        config = copy.deepcopy(self.config)
                        config["packageRules"][i][key] = [*rule.get(key, []), value]
                        self.assertEqual(findings(config), [f"stop label hold in {key} of {label}"])

    def test_stop_label_fails_in_nested_blocks(self) -> None:
        rule = name(self.config["packageRules"][0], 0)
        for key in ("labels", "addLabels"):
            for block in ("major", "lockFileMaintenance", "cargo"):
                with self.subTest(block=block, key=key):
                    config = {**copy.deepcopy(self.config), block: {key: ["hold"]}}
                    self.assertIn(f"stop label hold in {key} of {block}", findings(config))
            with self.subTest(block="vulnerabilityAlerts.major", key=key):
                config = copy.deepcopy(self.config)
                config["vulnerabilityAlerts"]["major"] = {key: ["hold"]}
                self.assertIn(
                    f"stop label hold in {key} of vulnerabilityAlerts.major", findings(config)
                )
            with self.subTest(block="packageRules[0].minor", key=key):
                config = copy.deepcopy(self.config)
                config["packageRules"][0]["minor"] = {key: ["hold"]}
                self.assertIn(f"stop label hold in {key} of {rule}.minor", findings(config))

    def test_stop_label_fails_as_a_bare_string(self) -> None:
        for key in ("labels", "addLabels"):
            with self.subTest(key=key):
                config = {**copy.deepcopy(self.config), key: "hold"}
                self.assertIn(f"stop label hold in {key} of top level", findings(config))
                config[key] = "on-hold"
                self.assertEqual(stop_label_findings(config), [])

    def test_nested_block_with_another_label_passes(self) -> None:
        config = {**copy.deepcopy(self.config), "lockFileMaintenance": {"addLabels": ["deps"]}}
        self.assertEqual(stop_label_findings(config), [])

    def test_only_catch_all_is_exempt(self) -> None:
        self.assertEqual(leak_exempt(self.config), ["Other dependencies (minor + patch)"])

    def test_ci_node_carries_review_label(self) -> None:
        rule = next(r for r in self.config["packageRules"] if r.get("groupName") == "CI Node.js")
        self.assertIn(REVIEW, rule.get("addLabels", []))

    def test_missing_ci_node_review_label_fails(self) -> None:
        config = copy.deepcopy(self.config)
        rule = next(r for r in config["packageRules"] if r.get("groupName") == "CI Node.js")
        rule.pop("addLabels", None)
        self.assertIn("reviewed rule CI Node.js lacks addLabels manual-review", findings(config))

    def test_catch_all_review_label_leaks(self) -> None:
        config = copy.deepcopy(self.config)
        config["packageRules"][0]["addLabels"] = [REVIEW]
        self.assertIn(
            "manual-review on Other dependencies (minor + patch) reaches an automerged update",
            findings(config),
        )

    def test_separate_label_only_rule_fails(self) -> None:
        config = copy.deepcopy(self.config)
        config["packageRules"].append({"matchPackageNames": ["numpy"], "addLabels": [REVIEW]})
        index = len(config["packageRules"]) - 1
        self.assertIn(f"manual-review outside a reviewed rule: {index}", findings(config))

    def test_automerge_rule_with_review_label_fails(self) -> None:
        config = copy.deepcopy(self.config)
        rule = next(
            r
            for r in config["packageRules"]
            if r.get("groupName") == "GitHub Actions (minor + patch)"
        )
        rule["addLabels"] = [REVIEW]
        self.assertIn(
            "manual-review outside a reviewed rule: GitHub Actions (minor + patch)",
            findings(config),
        )

    def test_regex_negated_range_overlaps_literal(self) -> None:
        for left, right in (
            ("/^foo[^A-Z]$/", "foob"),
            ("foob", "/^foo[^A-Z]$/"),
            ("/^fo[^O]$/", "foo"),
            ("foo", "/^fo[^O]$/"),
            ("/^fo[^O]$/", "FOO"),
            ("FOO", "/^fo[^O]$/"),
        ):
            with self.subTest(left=left, right=right):
                self.assertTrue(pair_overlap(left, right))
        for package in ("foo", "FOO"):
            with self.subTest(package=package):
                rules: list[Rule] = [
                    {
                        "matchManagers": ["npm"],
                        "matchDatasources": ["npm"],
                        "matchPackageNames": ["/^fo[^O]$/"],
                        "automerge": False,
                        "addLabels": [REVIEW],
                    },
                    {
                        "matchManagers": ["npm"],
                        "matchDatasources": ["npm"],
                        "matchPackageNames": [package],
                        "automerge": True,
                    },
                ]
                self.assertEqual(
                    policy_findings({"packageRules": rules}),
                    ["manual-review on 0 reaches an automerged update"],
                )
                config = copy.deepcopy(self.config)
                index = len(config["packageRules"])
                config["packageRules"].extend(rules)
                self.assertIn(
                    f"manual-review on {index} reaches an automerged update", findings(config)
                )

    def test_unknown_selectors_name_the_rule_and_key(self) -> None:
        for label, key in (
            ("CI Node.js", "matchNewValue"),
            ("GitHub Actions (minor + patch)", "excludePackageNames"),
        ):
            with self.subTest(label=label, key=key):
                config = copy.deepcopy(self.config)
                rule = next(r for r in config["packageRules"] if r.get("groupName") == label)
                rule[key] = "/^99[.]/" if key == "matchNewValue" else ["foo"]
                self.assertIn(f"unsupported selector {key} on {label}", findings(config))

    def test_top_level_review_label_fails(self) -> None:
        for key in ("labels", "addLabels"):
            with self.subTest(key=key):
                config = {**self.config, key: [REVIEW]}
                self.assertIn(f"manual-review in top-level {key}", findings(config))

    def test_automerge_labels_review_label_fails(self) -> None:
        config = copy.deepcopy(self.config)
        label = "GitHub Actions (minor + patch)"
        rule = next(r for r in config["packageRules"] if r.get("groupName") == label)
        rule["labels"] = [REVIEW]
        self.assertIn(f"manual-review outside a reviewed rule: {label}", findings(config))

    def test_pre_commit_review_label_and_reviewed_labels_only_fail(self) -> None:
        config = copy.deepcopy(self.config)
        config["packageRules"].append({"matchManagers": ["pre-commit"], "labels": [REVIEW]})
        index = len(config["packageRules"]) - 1
        self.assertIn(f"manual-review outside a reviewed rule: {index}", findings(config))

        reviewed_config = copy.deepcopy(self.config)
        rule = next(
            r for r in reviewed_config["packageRules"] if r.get("groupName") == "CI Node.js"
        )
        rule.pop("addLabels", None)
        rule["labels"] = [REVIEW]
        errors = findings(reviewed_config)
        self.assertIn("reviewed rule CI Node.js lacks addLabels manual-review", errors)
        self.assertIn("missing reviewed rule: CI Node.js", errors)

    def test_bump_overlaps_version_update_types(self) -> None:
        bump = {"matchUpdateTypes": ["bump"]}
        for version in ("major", "minor", "patch"):
            with self.subTest(version=version):
                update = {"matchUpdateTypes": [version]}
                self.assertTrue(co_match(bump, update))
                self.assertTrue(co_match(update, bump))

    def test_distinct_dep_types_can_co_match(self) -> None:
        self.assertTrue(co_match({"matchDepTypes": ["dependencies"]}, {"matchDepTypes": ["dev"]}))

    def test_missing_reviewed_rule_fails(self) -> None:
        config = copy.deepcopy(self.config)
        label = "Renovate self-hosted action"
        config["packageRules"] = [r for r in config["packageRules"] if r.get("groupName") != label]
        self.assertIn(f"missing reviewed rule: {label}", findings(config))

    def test_review_after_automerge_wins(self) -> None:
        rules = [
            {"matchPackageNames": ["foo"], "automerge": True},
            {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]},
        ]
        self.assertFalse(leaks(rules, 1))
        self.assertEqual(policy_findings({"packageRules": rules}), [])

    def test_later_reviewed_superset_settles_overlap(self) -> None:
        rules = [
            {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]},
            {"matchManagers": ["custom.regex"], "automerge": True},
            {"matchPackageNames": ["foo", "bar"], "automerge": False, "addLabels": [REVIEW]},
        ]
        self.assertFalse(leaks(rules, 0))
        self.assertEqual(policy_findings({"packageRules": rules}), [])

    def test_disjoint_update_types(self) -> None:
        self.assertFalse(co_match({"matchUpdateTypes": ["major"]}, {"matchUpdateTypes": ["minor"]}))

    def test_regex_against_concrete(self) -> None:
        for pattern, value, expected in (
            ("/^foo/", "foobar", True),
            ("/^foo/", "barfoo", False),
            ("/^foo/i", "barfoo", False),
            ("/^foo/i", "FOObar", True),
            ("/(?<prefix>foo)/", "foobar", True),
        ):
            with self.subTest(pattern=pattern, value=value):
                left = {"matchPackageNames": [pattern]}
                right = {"matchPackageNames": [value]}
                self.assertEqual(co_match(left, right), expected)
                self.assertEqual(co_match(right, left), expected)

    def test_current_value_accepts_a_string(self) -> None:
        rule = {"matchCurrentValue": "24.04"}
        self.assertTrue(co_match(rule, {"matchCurrentValue": ["24.04"]}))
        self.assertFalse(co_match(rule, {"matchCurrentValue": "26.04"}))
        self.assertTrue(covers({"matchCurrentValue": "/^24/"}, rule))

    def test_unknown_pattern_overlap_is_conservative(self) -> None:
        for left, right in (("foo*", "bar"), ("!foo", "foo"), ("/^foo/", "/^bar/")):
            with self.subTest(left=left, right=right):
                self.assertTrue(may_overlap([left], [right]))
                self.assertTrue(may_overlap([right], [left]))

    def test_glob_metacharacters_cannot_hide_leaks(self) -> None:
        for pattern, value in (("foo?", "fooa"), ("foo[ab]", "fooa"), ("{foo,bar}", "foo")):
            with self.subTest(pattern=pattern):
                rules = [
                    {"matchPackageNames": [pattern], "automerge": False, "addLabels": [REVIEW]},
                    {"matchPackageNames": [value], "automerge": True},
                ]
                self.assertTrue(pair_overlap(pattern, value))
                self.assertIn(
                    "manual-review on 0 reaches an automerged update",
                    policy_findings({"packageRules": rules}),
                )

    def test_case_insensitive_exact_overlap_and_coverage(self) -> None:
        self.assertTrue(pair_overlap("numpy", "NumPy"))
        self.assertTrue(pair_overlap("/^NUMPY$/", "numpy"))
        rules = [
            {"matchPackageNames": ["numpy"], "automerge": False, "addLabels": [REVIEW]},
            {"matchPackageNames": ["NumPy"], "automerge": True},
        ]
        self.assertIn(
            "manual-review on 0 reaches an automerged update",
            policy_findings({"packageRules": rules}),
        )
        self.assertFalse(covers({"matchPackageNames": ["/^numpy$/"]}, rules[0]))
        self.assertTrue(covers({"matchPackageNames": ["/^numpy$/i"]}, rules[0]))
        self.assertTrue(covers({"matchPackageNames": ["NumPy"]}, rules[0]))

    def test_later_review_exclusions_control_settlement(self) -> None:
        rules = [
            {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]},
            {"matchManagers": ["custom.regex"], "automerge": True},
            {
                "matchPackageNames": ["foo", "bar", "!foo"],
                "automerge": False,
                "addLabels": [REVIEW],
            },
        ]
        self.assertIn(
            "manual-review on 0 reaches an automerged update",
            policy_findings({"packageRules": rules}),
        )
        rules[2]["matchPackageNames"] = ["foo", "bar", "!baz"]
        self.assertFalse(leaks(rules, 0))

    def test_coverage_requires_proof_in_every_dimension(self) -> None:
        reviewed = {"matchPackageNames": ["foo", "bar"]}
        self.assertFalse(covers({"matchPackageNames": ["foo"]}, reviewed))
        self.assertFalse(covers({"matchManagers": ["npm"]}, reviewed))
        self.assertFalse(covers({"matchPackageNames": ["*"]}, reviewed))
        self.assertFalse(covers({"matchPackageNames": ["!baz"]}, reviewed))
        self.assertTrue(covers({}, {"matchPackageNames": ["/^foo/"]}))
        self.assertFalse(covers(reviewed, {"matchPackageNames": ["/^foo/"]}))
        self.assertTrue(covers({"matchPackageNames": ["/^(foo|bar)$/i"]}, reviewed))

    def test_enabled_trace_follows_matching_rules_in_order(self) -> None:
        stay_disabled: list[Rule] = [
            {
                "matchManagers": ["npm"],
                "matchDatasources": ["npm"],
                "matchPackageNames": ["foo"],
                "enabled": False,
                "automerge": False,
                "addLabels": [REVIEW],
            },
            {
                "matchManagers": ["npm"],
                "matchDatasources": ["npm"],
                "matchPackageNames": ["foo"],
                "automerge": True,
            },
        ]
        reenabled = copy.deepcopy(stay_disabled)
        reenabled[1]["enabled"] = True
        self.assertTrue(leaks(reenabled, 0))
        self.assertEqual(
            policy_findings({"packageRules": reenabled}),
            ["manual-review on 0 reaches an automerged update"],
        )
        config = copy.deepcopy(self.config)
        index = len(config["packageRules"])
        config["packageRules"].extend(copy.deepcopy(reenabled))
        self.assertIn(f"manual-review on {index} reaches an automerged update", findings(config))

        self.assertFalse(leaks(stay_disabled, 0))
        self.assertEqual(policy_findings({"packageRules": stay_disabled}), [])
        config["packageRules"][-1].pop("enabled")
        self.assertEqual(findings(config), [])

    def test_later_disabled_or_reenabled_rules_control_settlement(self) -> None:
        rules: list[Rule] = [
            {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]},
            {"matchPackageNames": ["foo"], "automerge": True, "enabled": False},
        ]
        self.assertFalse(leaks(rules, 0))
        self.assertEqual(policy_findings({"packageRules": rules}), [])
        rules.append({"matchPackageNames": ["foo"], "enabled": True})
        self.assertTrue(leaks(rules, 0))
        self.assertEqual(
            policy_findings({"packageRules": rules}),
            ["manual-review on 0 reaches an automerged update"],
        )
        rules.append({"matchPackageNames": ["foo"], "automerge": False, "enabled": False})
        self.assertFalse(leaks(rules, 0))
        self.assertEqual(policy_findings({"packageRules": rules}), [])

        disabled_required = copy.deepcopy(self.config)
        disabled_required["packageRules"].append(
            {"matchManagers": ["custom.regex"], "matchDepNames": ["node"], "enabled": False}
        )
        self.assertIn("missing reviewed rule: CI Node.js", findings(disabled_required))

    def test_disjoint_file_names_still_co_match(self) -> None:
        rules: list[Rule] = [
            {"matchFileNames": ["package.json"], "automerge": False, "addLabels": [REVIEW]},
            {"matchFileNames": ["package-lock.json"], "automerge": True},
        ]
        self.assertEqual(
            policy_findings({"packageRules": rules}),
            ["manual-review on 0 reaches an automerged update"],
        )
        self.assertTrue(co_match(rules[0], rules[1]))
        self.assertTrue(covers({"matchFileNames": ["package.json"]}, rules[0]))
        self.assertFalse(covers({"matchFileNames": ["package-lock.json"]}, rules[0]))

    def test_unmodeled_match_or_exclude_blocks_coverage(self) -> None:
        rules: list[Rule] = [
            {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]},
            {"matchManagers": ["custom.regex"], "automerge": True},
            {
                "matchPackageNames": ["foo"],
                "matchNewValue": "/^2\\./",
                "automerge": False,
                "addLabels": [REVIEW],
            },
        ]
        self.assertEqual(
            policy_findings({"packageRules": rules}),
            [
                "manual-review on 0 reaches an automerged update",
                "unsupported selector matchNewValue on 2",
            ],
        )
        self.assertFalse(
            covers({"matchPackageNames": ["foo"], "excludePackageNames": ["bar"]}, rules[0])
        )
        self.assertTrue(covers(rules[0], rules[2]))

    def test_override_package_name_rewrite_is_refused(self) -> None:
        rules: list[Rule] = [
            {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]},
            {"matchPackageNames": ["foo"], "overridePackageName": "bar"},
            {"matchPackageNames": ["bar"], "automerge": True},
        ]
        self.assertEqual(
            policy_findings({"packageRules": rules}),
            ["unsupported override overridePackageName on 1"],
        )
        config = copy.deepcopy(self.config)
        index = len(config["packageRules"])
        config["packageRules"].extend(rules)
        self.assertIn(f"unsupported override overridePackageName on {index + 1}", findings(config))

    def test_override_dep_name_and_datasource_without_automerge_fail(self) -> None:
        for key, value in (
            ("overrideDepName", "renamed-dep"),
            ("overrideDatasource", "pypi"),
        ):
            with self.subTest(key=key):
                label = f"{key}-rule"
                rule: Rule = {"matchPackageNames": ["foo"], "groupName": label, key: value}
                self.assertEqual(
                    policy_findings({"packageRules": [rule]}),
                    [f"unsupported override {key} on {label}"],
                )
                config = copy.deepcopy(self.config)
                config["packageRules"].append(rule)
                self.assertEqual(findings(config), [f"unsupported override {key} on {label}"])

    def test_override_keys_block_coverage(self) -> None:
        reviewed: Rule = {"matchPackageNames": ["foo"], "automerge": False, "addLabels": [REVIEW]}
        for key in OVERRIDE_KEYS:
            with self.subTest(key=key):
                self.assertFalse(covers({"matchPackageNames": ["foo"], key: "bar"}, reviewed))
                self.assertFalse(covers({key: "bar"}, reviewed))
        rules: list[Rule] = [
            reviewed,
            {"matchManagers": ["custom.regex"], "automerge": True},
            {
                "matchPackageNames": ["foo"],
                "overridePackageName": "bar",
                "automerge": False,
                "addLabels": [REVIEW],
            },
        ]
        self.assertTrue(leaks(rules, 0))
        self.assertEqual(
            policy_findings({"packageRules": rules}),
            [
                "manual-review on 0 reaches an automerged update",
                "unsupported override overridePackageName on 2",
            ],
        )

    def test_override_word_in_metadata_is_allowed(self) -> None:
        for field in ("description", "groupName"):
            with self.subTest(field=field):
                rule: Rule = {
                    "matchPackageNames": ["foo"],
                    field: "override group mentioning overridePackageName",
                }
                self.assertEqual(policy_findings({"packageRules": [rule]}), [])
                config = copy.deepcopy(self.config)
                config["packageRules"].append(rule)
                self.assertEqual(findings(config), [])

    def test_regex_delimiters_and_invalid_body(self) -> None:
        """Mirror Renovate's /.../i? delimiter stripping and invalid-regex handling."""
        slash_i = regex("/i")
        empty = regex("/")
        foo_i = regex("/foo/i")
        if slash_i is None or empty is None or foo_i is None:
            self.fail("expected valid slash-delimited regexes to compile")
        self.assertIsNotNone(slash_i.search("xiy"))
        self.assertIsNotNone(slash_i.search("xIy"))
        self.assertIsNone(slash_i.search("foo"))
        self.assertFalse(covers({"matchPackageNames": ["/i"]}, {"matchPackageNames": ["foo"]}))
        self.assertIsNotNone(empty.search("anything"))
        self.assertIsNotNone(foo_i.search("FOO"))
        self.assertIsNone(foo_i.search("bar"))
        self.assertIsNone(regex("/(/"))
        self.assertIsNone(regex("/+/"))
        self.assertFalse(concrete("/+/"))

    def test_scoped_inline_flags_disable_case_shortcuts(self) -> None:
        """Treat regexes with inline flag groups conservatively for overlap and coverage."""
        self.assertTrue(pair_overlap("/(?-i:^foo$)/i", "FOO"))
        self.assertTrue(pair_overlap("FOO", "/(?-i:^foo$)/i"))
        self.assertFalse(matches("/(?-i:^foo$)/i", "foo"))
        self.assertFalse(pair_overlap("/(?:^foo$)/i", "BAR"))
        self.assertTrue(matches("/(?:^foo$)/i", "foo"))
        # Bounded by the 3 inline-flag pattern cases.
        for pattern in ("/(?i)^foo$/", "/(?-i:^foo$)/i", "/(?s:^foo$)/i"):
            with self.subTest(pattern=pattern):
                self.assertTrue(pair_overlap(pattern, "BAR"))
                self.assertFalse(matches(pattern, "foo"))
        non_flag_groups = (
            "/(?<name>^foo$)/i",
            "/(?P<name>^foo$)/i",
            "/(?:^foo$)/i",
            "/(?=^foo$)foo/i",
            "/(?!bar)^foo$/i",
            "/(?<=^)foo$/i",
            "/(?<!a)^foo$/i",
        )
        # Bounded by the 7 non-flag group pattern cases.
        for pattern in non_flag_groups:
            with self.subTest(pattern=pattern):
                self.assertFalse(pair_overlap(pattern, "BAR"))
                self.assertTrue(matches(pattern, "foo"))

    def test_legacy_selectors_are_unsupported_and_block_coverage(self) -> None:
        """Refuse legacy Renovate packageRules selectors before migration can hide them."""
        self.assertFalse(
            covers({"packageNames": ["foo"], "automerge": True}, {"matchPackageNames": ["foo"]})
        )
        self.assertEqual(
            policy_findings({"packageRules": [{"packageNames": ["foo"], "automerge": True}]}),
            ["unsupported selector packageNames on 0"],
        )
        # Bounded by len(LEGACY_SELECTORS) (15 legacy selector keys).
        for key in sorted(LEGACY_SELECTORS):
            with self.subTest(key=key):
                rule: Rule = {key: ["foo"], "automerge": True}
                self.assertFalse(covers(rule, {"matchPackageNames": ["foo"]}))
                self.assertEqual(
                    policy_findings({"packageRules": [rule]}),
                    [f"unsupported selector {key} on 0"],
                )

    def test_review_label_comparison_is_case_insensitive(self) -> None:
        """Compare manual-review case-insensitively in top-level, reviewed, and automerge label lists."""
        reviewed: Rule = {
            "matchPackageNames": ["foo"],
            "automerge": False,
            "addLabels": ["Manual-Review"],
        }
        self.assertEqual(policy_findings({"packageRules": [reviewed]}), [])
        held_config = copy.deepcopy(self.config)
        ci_node = next(r for r in held_config["packageRules"] if r.get("groupName") == "CI Node.js")
        ci_node["addLabels"] = ["Manual-Review"]
        self.assertEqual(findings(held_config), [])
        automerge: Rule = {
            "matchPackageNames": ["foo"],
            "automerge": True,
            "labels": ["MANUAL-REVIEW"],
        }
        self.assertIn(
            "manual-review outside a reviewed rule: 0",
            policy_findings({"packageRules": [automerge]}),
        )
        self.assertEqual(
            policy_findings({"addLabels": ["Manual-Review"], "packageRules": []}),
            ["manual-review in top-level addLabels"],
        )
        self.assertEqual(
            policy_findings({"labels": ["MANUAL-REVIEW"], "packageRules": []}),
            ["manual-review in top-level labels"],
        )


if __name__ == "__main__":
    unittest.main()
