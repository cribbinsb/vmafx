#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Shared validation for the ``measured_sources`` list of tidy baselines."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def measured_sources(data: Any, *, source: str = "") -> list[str]:
    """Return the validated source list of one baseline document.

    A baseline without a source list, or with a list that is not made of
    non-empty source-path strings, is invalid. Every reader fails closed on it
    instead of treating the missing or malformed field as an empty list.
    """
    prefix = f"{source}: " if source else ""
    if not isinstance(data, dict):
        raise ValueError(f"{prefix}baseline must be a JSON object")
    if "measured_sources" not in data:
        raise ValueError(f"{prefix}baseline is missing measured_sources")
    sources = data["measured_sources"]
    if not isinstance(sources, list) or any(
        not isinstance(path, str) or not path.strip() for path in sources
    ):
        raise ValueError(f"{prefix}measured_sources must be a list of source-path strings")
    return list(sources)


def load_measured_sources(path: Path) -> list[str]:
    """Read and validate ``measured_sources`` from the baseline at *path*."""
    return measured_sources(json.loads(path.read_text(encoding="utf-8")), source=str(path))
