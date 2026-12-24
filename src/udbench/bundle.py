# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""What a bundle is: a folder with a ``manifest.yaml`` that names its id."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .errors import BundleError, BundleNotFound

MANIFEST = "manifest.yaml"
BENCHMARK = "benchmark.yaml"
MAX_YAML_BYTES = 2 << 20
NO_MANIFEST = f"bundle must contain {MANIFEST} at the root or inside a single top-level folder"

PUBLISH_KEYS = ("id", "name", "category", "format", "description")
_PUBLISH_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,63}")
# Wider than what can be published: local and derived bundles use dots, capitals and underscores.
_LOCAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")


def check_id(benchmark_id: object) -> str:
    """Return the id when it is safe to use as a folder name, else raise ``BundleError``."""
    if not isinstance(benchmark_id, str) or not _LOCAL_ID.fullmatch(benchmark_id) or ".." in benchmark_id:
        raise BundleError(f"invalid benchmark id: {benchmark_id!r}")
    return benchmark_id


def parse_yaml_mapping(data: bytes, label: str) -> dict[str, Any]:
    """The YAML mapping in ``data``. Raises ``BundleError`` naming ``label`` for anything else."""
    if len(data) > MAX_YAML_BYTES:
        raise BundleError(f"{label} is larger than {MAX_YAML_BYTES >> 20} MiB")
    try:
        value = yaml.safe_load(data)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:  # ValueError: an impossible date, for example
        raise BundleError(f"{label} is not valid YAML: {str(exc)[:200]}") from None
    if not isinstance(value, dict):
        raise BundleError(f"{label} must be a mapping")
    return value


def read_yaml_mapping(path: Path) -> dict[str, Any]:
    """``parse_yaml_mapping`` for a file, reading no more than the size limit."""
    with path.open("rb") as fh:
        return parse_yaml_mapping(fh.read(MAX_YAML_BYTES + 1), path.name)


@dataclass(frozen=True)
class Manifest:
    """``manifest.yaml``. Only ``id`` is required to read a bundle; ``publish_problems`` lists what BenchHub needs."""

    id: str
    name: str = ""
    category: str = ""
    format: str = ""
    """Lowercase. Empty in bundles older than BenchHub."""
    schema: str | None = None
    """As declared. ``None`` when the bundle names none: the reader picks its own default."""
    version: str = ""
    description: str = ""
    scenes: tuple[str, ...] = ()
    """Names under ``preset_scenes`` when there are any, else under ``scenes``."""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Manifest:
        if data.get("id") is None:
            raise BundleError(f"{MANIFEST} has no id")
        schema = data.get("schema")
        return cls(
            id=check_id(str(data["id"])),
            name=_text(data, "name"),
            category=_text(data, "category"),
            format=_text(data, "format").strip().lower(),
            schema=None if schema is None else str(schema),
            version=_text(data, "version"),
            description=_text(data, "description"),
            scenes=_scene_names(data.get("preset_scenes") or data.get("scenes")),
            raw=data,
        )


def _text(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    return "" if value is None else str(value)


def _scene_names(entries: object) -> tuple[str, ...]:
    if entries is None:
        return ()
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise BundleError(f"{MANIFEST} scenes must be a list of mappings")
    return tuple(_text(entry, "scene_id") or _text(entry, "name") for entry in entries)


def publish_problems(data: Mapping[str, Any]) -> list[str]:
    """Why BenchHub would refuse to publish a bundle with this manifest. Empty when it would not."""
    missing = [key for key in PUBLISH_KEYS if key not in data]
    if missing:
        return [f"{MANIFEST} is missing: {', '.join(missing)}"]
    problems = []
    if not _PUBLISH_ID.fullmatch(str(data["id"])):
        problems.append("manifest id must be lowercase letters, digits and dashes (2-64 chars)")
    if not isinstance(data["format"], str):
        problems.append("manifest format must be a string")
    if data.get("robot_type") is not None and not isinstance(data["robot_type"], str):
        problems.append("manifest robot_type must be a string")
    return problems


def root_prefix(names: Iterable[str]) -> str | None:
    """Where the bundle starts among these file paths: ``""``, ``"folder/"``, or None when there is no manifest.

    A bundle may be wrapped in one top-level folder. Loose files beside that folder and the ``__MACOSX`` folder that
    macOS adds do not matter; a second folder makes it ambiguous.
    """
    names = set(names)
    if MANIFEST in names:
        return ""
    folders = {name.split("/", 1)[0] for name in names if "/" in name} - {"__MACOSX"}
    if len(folders) != 1:
        return None
    prefix = f"{folders.pop()}/"
    return prefix if prefix + MANIFEST in names else None


def find_root(folder: Path) -> Path | None:
    """``root_prefix`` for a folder on disk."""
    if (folder / MANIFEST).is_file():
        return folder
    if not folder.is_dir():
        return None
    children = [child for child in folder.iterdir() if child.is_dir() and child.name != "__MACOSX"]
    return children[0] if len(children) == 1 and (children[0] / MANIFEST).is_file() else None


@dataclass(frozen=True)
class Bundle:
    """A bundle on disk."""

    path: Path
    """The folder that holds ``manifest.yaml``."""
    manifest: Manifest
    id: str
    """The id it is known by here. BenchHub may list a bundle under another id than its manifest has."""
    sha256: str | None = None
    """Of the archive it was downloaded as. ``None`` for a local folder, whose content nobody has pinned."""

    @classmethod
    def open(cls, path: str | Path, *, expected_id: str | None = None, sha256: str | None = None) -> Bundle:
        """Read the bundle in ``path``, or in the single folder inside it.

        Raises:
            BundleNotFound: ``path`` holds no bundle.
            BundleError: The manifest is invalid, or its id is not ``expected_id``.
        """
        folder = Path(path).expanduser().resolve()
        root = find_root(folder)
        if root is None:
            why = NO_MANIFEST if folder.is_dir() else "no such folder"
            raise BundleNotFound(f"no bundle in {folder}: {why}")
        try:
            manifest = Manifest.from_mapping(read_yaml_mapping(root / MANIFEST))
        except BundleError as exc:
            raise BundleError(f"{root}: {exc}") from None
        if expected_id is not None and manifest.id != expected_id:
            raise BundleError(f"{root} holds benchmark {manifest.id!r}, not {expected_id!r}")
        return cls(path=root, manifest=manifest, id=manifest.id, sha256=sha256)

    @property
    def schema(self) -> str | None:
        return self.manifest.schema

    def file(self, relative: str) -> Path:
        """Path of a file in the bundle, given relative to its root with ``/`` separators.

        Links inside a local bundle are followed: derived bundles link their assets from the source. An archive can
        never contain one.
        """
        parts = PurePosixPath(relative).parts
        if not parts or relative.startswith("/") or "\\" in relative or ":" in parts[0] or ".." in parts:
            raise BundleError(f"not a path inside the bundle: {relative!r}")
        path = self.path.joinpath(*parts)
        if not path.is_file():
            raise BundleNotFound(f"benchmark {self.id} has no {relative} (in {self.path})")
        return path
