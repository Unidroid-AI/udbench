# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Download bundles from BenchHub and upload them to it. Needs the ``hub`` extra.

The caller passes in its own API client, so this package never sees where an API key comes from.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .archive import folder_problems, pack
from .bundle import MANIFEST, Bundle, check_id, read_yaml_mapping
from .cache import Cache
from .errors import BundleError
from .transfer import Connect, Progress, connect, download_file, upload_parts


class Api(Protocol):
    """An authenticated BenchHub API client. It returns the decoded JSON and raises its own errors."""

    def get(self, path: str) -> Any: ...

    def post(self, path: str, *, json: Any) -> Any: ...


@dataclass(frozen=True)
class Uploaded:
    record: dict[str, Any]
    """The benchmark as BenchHub shows it, with its ``state`` and ``review_note``."""
    skipped: tuple[str, ...]
    """Files and folders that were left out of the archive."""


def download(
    api: Api,
    benchmark_id: str,
    *,
    cache: Cache | None = None,
    sha256: str | None = None,
    force: bool = False,
    progress: Progress | None = None,
    connect: Connect = connect,
) -> Bundle:
    """Download a bundle into the cache, unless that version is cached already.

    An interrupted download resumes on the next call. Two processes that want the same bundle download it once.

    Args:
        sha256: The version the caller was built for. BenchHub offering another one is an error.
        force: Download and unpack again even when the bundle is cached.

    Raises:
        BundleError: BenchHub has another version, the archive is unsafe, or a local folder is linked under this id.
        TransferError: The download failed.
    """
    check_id(benchmark_id)
    cache = cache or Cache()
    path = f"/v1/benchmarks/{benchmark_id}/download"
    info = api.get(path)
    if sha256 is not None and info["sha256"] != sha256.lower():
        raise BundleError(f"BenchHub has {benchmark_id} with sha256 {info['sha256']}, expected {sha256.lower()}")
    with cache.downloading(benchmark_id) as folder:
        if not force:
            cached = _cached(cache, benchmark_id)
            if cached is not None and cached.sha256 == info["sha256"]:
                return cached
        archive = download_file(lambda: api.get(path), info, folder / "bundle.zip", progress=progress, connect=connect)
        try:
            # BenchHub may list a bundle under another id than its manifest has. Its record is what counts.
            return cache.add(
                benchmark_id,
                archive,
                sha256=info["sha256"],
                meta={key: info[key] for key in ("source", "visibility") if info.get(key)},
                force=force,
                check_manifest_id=False,
            )
        finally:
            archive.unlink(missing_ok=True)


def _cached(cache: Cache, benchmark_id: str) -> Bundle | None:
    try:
        return cache.get(benchmark_id)
    except BundleError:  # damaged: download it again
        return None


def upload(
    api: Api,
    folder: str | Path,
    visibility: str,
    *,
    thumbnail: Path | None = None,
    progress: Progress | None = None,
    connect: Connect = connect,
) -> Uploaded:
    """Check, pack and upload a bundle folder. An admin then reviews it. ``progress`` counts parts.

    Raises:
        BundleError: BenchHub would refuse the folder. Nothing has been sent.
        TransferError: The upload failed.
    """
    problems = folder_problems(folder)
    if problems:
        raise BundleError("; ".join(problems))
    root = Bundle.open(folder).path
    manifest: Mapping[str, Any] = read_yaml_mapping(root / MANIFEST)
    extra = {}
    if thumbnail is not None:
        name = f"thumbnail{thumbnail.suffix.lower()}"
        manifest, extra = {**manifest, "thumbnail": name}, {name: thumbnail}
    with tempfile.TemporaryDirectory() as tmp:
        packed = pack(root, Path(tmp) / "bundle.zip", extra=extra)
        request = {
            "manifest": json.loads(json.dumps(manifest, default=str)),  # YAML dates have no JSON form
            "sha256": packed.sha256,
            "size_bytes": packed.size_bytes,
            "visibility": visibility,
        }
        info = api.post("/v1/benchmarks/uploads", json=request)
        urls = {part["part_number"]: part["url"] for part in info["parts"]}
        parts = upload_parts(packed.path, info["part_size"], urls, progress=progress, connect=connect)
    record = api.post(f"/v1/benchmarks/uploads/{info['benchmark_id']}/complete", json={"parts": parts})
    return Uploaded(record, packed.skipped)
