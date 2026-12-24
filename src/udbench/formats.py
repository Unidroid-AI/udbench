# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Checks on the content of a bundle. The same rules run on a folder before upload and on the uploaded zip."""

from __future__ import annotations

from collections.abc import Callable, Collection

from .bundle import (
    BENCHMARK,
    MANIFEST,
    NO_MANIFEST,
    Manifest,
    parse_yaml_mapping,
)
from .errors import BundleError

ISAAC_EVAL = "isaac-eval"
SCHEMA_SCENES = "tabletop/1"
"""One ``scenes/<task_id>-<scene_id>.json`` per scene."""
SCHEMA_TASKS = "tabletop/2"
"""One ``tasks/<task_id>.json`` per task."""
SCHEMAS = (SCHEMA_SCENES, SCHEMA_TASKS)

Read = Callable[[str], bytes]


def content_problems(
    names: Collection[str], read: Read, *, expected_id: str | None = None, format: str | None = None
) -> list[str]:
    """What is wrong with a bundle, given its file paths (relative to its root) and a way to read one.

    ``format`` replaces the one in the manifest, for a server that recorded it when the upload began. An unknown
    format gets only the checks that hold for every bundle.
    """
    if MANIFEST not in names:
        return [NO_MANIFEST]
    try:
        manifest = Manifest.from_mapping(parse_yaml_mapping(read(MANIFEST), MANIFEST))
    except BundleError as exc:
        return [str(exc)]
    problems = []
    if expected_id is not None and manifest.id != expected_id:
        problems.append(f"{MANIFEST} id {manifest.id!r} must equal the benchmark id {expected_id!r}")
    fmt = manifest.format if format is None else format.strip().lower()
    if fmt == ISAAC_EVAL:
        problems += _isaac_eval_problems(names, read, manifest)
    return problems


def _isaac_eval_problems(names: Collection[str], read: Read, manifest: Manifest) -> list[str]:
    if BENCHMARK not in names:
        return [f"{ISAAC_EVAL} bundles must contain {BENCHMARK} next to {MANIFEST}"]
    try:
        index = parse_yaml_mapping(read(BENCHMARK), BENCHMARK)
    except BundleError as exc:
        return [str(exc)]
    if manifest.schema is not None and manifest.schema not in SCHEMAS:
        return [f"{MANIFEST} declares schema {manifest.schema!r}; known: {', '.join(SCHEMAS)}"]
    tasks = index.get("tasks") or []
    if not isinstance(tasks, list) or not all(isinstance(task, dict) and "task_id" in task for task in tasks):
        return [f"{BENCHMARK} tasks must be a list of mappings with a task_id"]
    if manifest.schema != SCHEMA_TASKS:  # tabletop/1 also allows tasks that are composed and have no scene file
        return []
    missing = [str(t["task_id"]) for t in tasks if f"tasks/{t['task_id']}.json" not in names]
    if not missing:
        return []
    more = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
    return [f"{BENCHMARK} lists tasks without a file in tasks/: {', '.join(missing[:3])}{more}"]
