# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Small valid bundles for the tests of projects that read them."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from .bundle import BENCHMARK, MANIFEST
from .formats import ISAAC_EVAL, SCHEMA_TASKS


def bundle_files(
    benchmark_id: str = "demo-bench",
    *,
    schema: str | None = SCHEMA_TASKS,
    tasks: Sequence[str] = ("task_a", "task_b"),
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, bytes]:
    """The files of a publishable ``isaac-eval`` bundle. ``manifest`` overrides keys; a value of None drops the key."""
    header: dict[str, Any] = {
        "id": benchmark_id,
        "name": "Demo",
        "category": "manipulation",
        "format": ISAAC_EVAL,
        "schema": schema,
        "description": "A bundle for tests.",
        "version": "1.0.0",
        **(manifest or {}),
    }
    header = {key: value for key, value in header.items() if value is not None}
    index = {"version": benchmark_id, "tasks": [{"task_id": task, "layout": "l0"} for task in tasks]}
    files = {MANIFEST: yaml.safe_dump(header).encode(), BENCHMARK: yaml.safe_dump(index).encode()}
    for task in tasks:
        name = f"tasks/{task}.json" if schema == SCHEMA_TASKS else f"scenes/{task}-l0.json"
        files[name] = json.dumps({"task_id": task, "layout": "l0", "scene_id": "l0"}).encode()
    return files


def write_files(folder: Path, files: Mapping[str, bytes]) -> Path:
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


def zip_bytes(files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()
