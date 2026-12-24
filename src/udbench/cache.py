# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""The bundles on this machine, and the one way to look one up.

Layout, shared with earlier versions of ``udcli``::

    <root>/<id>/bundle/       the unpacked bundle, or a link to a local folder
    <root>/<id>/meta.json     benchmark_id, sha256, size_bytes, source, visibility
    <root>/<id>/files.json    size and sha256 of every file, for ``verify``
    <root>/.<id>.download/    a download in progress, or one that can be resumed

Changes to one id are made under a lock and swapped in complete, so a reader never sees half a bundle. Other names that
start with a dot are locks and leftovers of an interrupted change; the next change to that id cleans those up.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .archive import LIMITS, Limits, extract, sha256_file
from .bundle import NO_MANIFEST, Bundle, check_id, find_root
from .errors import BenchHubError, BundleError, BundleNotFound

BUNDLE_DIR_ENV = "ISAAC_EVAL_BUNDLE_DIR"
CACHE_ENV = "UNIDROID_CACHE_DIR"
HOME_ENV = "UNIDROID_HOME"
LINKED = "linked"


def cache_root(override: str | Path | None = None) -> Path:
    """``override``, else ``$UNIDROID_CACHE_DIR``, else ``bench-cache`` in ``$UNIDROID_HOME`` or ``~/.unidroid``."""
    chosen = override or os.environ.get(CACHE_ENV)
    if chosen:
        return Path(chosen).expanduser()
    return Path(os.environ.get(HOME_ENV) or "~/.unidroid").expanduser() / "bench-cache"


def resolve(
    benchmark_id: str | None = None, *, path: str | Path | None = None, cache_dir: str | Path | None = None
) -> Bundle:
    """Find a bundle on this machine. Never downloads.

    Looks at ``path``, then ``$ISAAC_EVAL_BUNDLE_DIR``, then the cache, and stops at the first that is set. A bundle
    with another id is an error, never a silent substitute. Without ``benchmark_id``, any bundle at ``path`` or
    ``$ISAAC_EVAL_BUNDLE_DIR`` is accepted.

    Raises:
        BundleNotFound: The bundle is not there.
        BundleError: The bundle is invalid or has another id.
    """
    explicit = path or os.environ.get(BUNDLE_DIR_ENV)
    if explicit:
        return Bundle.open(explicit, expected_id=benchmark_id)
    if benchmark_id is None:
        raise BundleNotFound(f"no benchmark id, path or ${BUNDLE_DIR_ENV} given")
    cache = Cache(cache_dir)
    bundle = cache.get(benchmark_id)
    if bundle is None:
        raise BundleNotFound(
            f"benchmark {benchmark_id} is not in {cache.root}; run `udcli bench download {benchmark_id}`"
        )
    return bundle


@dataclass(frozen=True)
class Entry:
    id: str
    path: Path
    sha256: str | None
    source: str
    """Where it came from. ``linked`` for a local folder."""

    @property
    def linked(self) -> bool:
        return self.source == LINKED


class Cache:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = cache_root(root)

    # ------------------------------------------------------------ reading

    def get(self, benchmark_id: str) -> Bundle | None:
        """The cached bundle, or None. Raises ``BundleError`` when what is cached is not that bundle."""
        home = self.root / check_id(benchmark_id)
        bundle = self._read(home)
        if bundle is None and os.access(self._lock_path(home.name), os.W_OK):  # not in a read-only cache
            with self._lock(home.name):  # another process may be swapping it in right now
                bundle = self._read(home)
        return bundle

    def _read(self, home: Path) -> Bundle | None:
        folder = home / "bundle"
        if find_root(folder) is None:
            if folder.is_symlink():
                raise BundleNotFound(f"benchmark {home.name} is linked to {os.readlink(folder)}, which has no bundle")
            return None
        sha256 = _read_json(home / "meta.json").get("sha256") or None
        # A recorded sha256 means that ``add`` accepted this archive under this id. A link can change at any time.
        bundle = Bundle.open(folder, expected_id=None if sha256 else home.name, sha256=sha256)
        return replace(bundle, id=home.name)

    def _intact(self, home: Path) -> Bundle | None:
        try:
            return self._read(home)
        except BundleError:  # damaged, so it may be replaced
            return None

    def entries(self) -> list[Entry]:
        """Every cached and linked bundle, by id."""
        found = []
        for home in sorted(self.root.iterdir()) if self.root.is_dir() else []:
            folder = home / "bundle"
            if home.name.startswith(".") or not (folder.is_dir() or folder.is_symlink()):
                continue
            meta = _read_json(home / "meta.json")
            source = LINKED if folder.is_symlink() else str(meta.get("source") or "hosted")
            found.append(Entry(home.name, folder, meta.get("sha256") or None, source))
        return found

    def verify(self, benchmark_id: str) -> list[str]:
        """What changed in a cached bundle since it was unpacked: missing, changed and added files.

        This finds accidental edits. It is no protection against someone who can also edit the record.

        Raises:
            BundleNotFound: The bundle is not cached.
            BenchHubError: There is nothing to compare with: a linked folder, or a download by an older ``udcli``.
        """
        home = self.root / check_id(benchmark_id)
        folder = home / "bundle"
        if folder.is_symlink():
            raise BenchHubError(f"benchmark {benchmark_id} is a linked folder, so it has no recorded content")
        if not folder.is_dir():
            raise BundleNotFound(f"benchmark {benchmark_id} is not in {self.root}")
        records = _read_json(home / "files.json")
        if not records:
            raise BenchHubError(
                f"benchmark {benchmark_id} has no file record; get one with "
                f"`udcli bench download --force {benchmark_id}`"
            )
        problems = []
        for name, record in sorted(records.items()):
            path = folder / name
            if path.is_symlink() or not path.is_file():
                problems.append(f"missing: {name}")
            elif path.stat().st_size != record["size"] or sha256_file(path) != record["sha256"]:
                problems.append(f"changed: {name}")
        for parent, folders, names in os.walk(folder):
            links = [name for name in folders if os.path.islink(os.path.join(parent, name))]
            for name in [*links, *names]:
                relative = Path(parent, name).relative_to(folder).as_posix()
                if relative not in records:
                    problems.append(f"added: {relative}")
        return sorted(problems)

    # ------------------------------------------------------------ changing

    def add(
        self,
        benchmark_id: str,
        archive: str | Path,
        *,
        sha256: str | None = None,
        meta: Mapping[str, Any] | None = None,
        force: bool = False,
        check_manifest_id: bool = True,
        limits: Limits = LIMITS,
    ) -> Bundle:
        """Unpack a downloaded archive into the cache. The archive itself is left alone.

        Nothing happens when the same archive is cached already, unless ``force``. An older bundle under this id stays
        until the new one is complete. ``meta`` is stored next to the bundle. Turn ``check_manifest_id`` off only when
        BenchHub itself said that this sha256 is this benchmark.

        Raises:
            BundleError: The archive does not match ``sha256``, is unsafe, or holds another benchmark; or a local
                folder is linked under this id.
        """
        check_id(benchmark_id)
        archive = Path(archive)
        digest = sha256_file(archive)
        if sha256 is not None and digest != sha256.lower():
            raise BundleError(f"{archive.name} has sha256 {digest}, expected {sha256.lower()}")
        with self._lock(benchmark_id) as (home, staging):
            self._refuse_link(home)
            cached = None if force else self._intact(home)
            if cached is not None and cached.sha256 == digest:
                return cached
            records = extract(archive, staging / "unpacked", limits=limits)
            root = find_root(staging / "unpacked")
            if root is None:
                raise BundleError(f"{archive.name}: {NO_MANIFEST}")
            Bundle.open(root, expected_id=benchmark_id if check_manifest_id else None)
            prefix = "" if root == staging / "unpacked" else f"{root.name}/"
            root.rename(staging / "bundle")
            shutil.rmtree(staging / "unpacked", ignore_errors=True)  # what lay beside a wrapped bundle
            files = {name[len(prefix) :]: asdict(r) for name, r in records.items() if name.startswith(prefix)}
            _write_json(staging / "files.json", files)
            size = archive.stat().st_size
            fixed = {"benchmark_id": benchmark_id, "sha256": digest, "size_bytes": size}
            _write_json(staging / "meta.json", {"source": "hosted", **(meta or {}), **fixed})
            self._swap(home, staging)
            bundle = self._read(home)
        assert bundle is not None
        return bundle

    def link(self, folder: str | Path, benchmark_id: str | None = None) -> Bundle:
        """Make a local bundle folder available under its id, without copying it. Replaces an earlier link.

        Raises:
            BundleError: A downloaded bundle has this id. Remove it first.
        """
        source = Bundle.open(folder, expected_id=benchmark_id)
        with self._lock(source.id) as (home, staging):
            current = home / "bundle"
            if current.exists() and not current.is_symlink():
                raise BundleError(f"benchmark {source.id} is already downloaded in {home}; remove it first")
            staging.mkdir()
            (staging / "bundle").symlink_to(source.path, target_is_directory=True)
            _write_json(
                staging / "meta.json",
                {"benchmark_id": source.id, "sha256": "", "size_bytes": 0, "source": LINKED},
            )
            self._swap(home, staging)
        return source

    def _refuse_link(self, home: Path) -> None:
        if (home / "bundle").is_symlink():
            raise BundleError(f"benchmark {home.name} is linked to a local folder; remove the link first")

    @contextmanager
    def downloading(self, benchmark_id: str) -> Iterator[Path]:
        """The folder to download an archive of this benchmark into. One process at a time; others wait here.

        What is left in it when an error ends the block stays, so that the download can resume.
        """
        check_id(benchmark_id)
        self._refuse_link(self.root / benchmark_id)
        folder = self._download_path(benchmark_id)
        with _locked(self.root / f"{folder.name}.lock"):
            folder.mkdir(exist_ok=True)
            try:
                yield folder
            except BaseException:
                if not any(folder.iterdir()):
                    folder.rmdir()
                raise
            _remove_tree(folder)

    def remove(self, benchmark_id: str) -> bool:
        """Delete a cached bundle and any unfinished download of it. For a linked folder, only the link goes.

        Returns whether there was anything. Raises ``BenchHubError`` while another process downloads it.
        """
        check_id(benchmark_id)
        partial = self._download_path(benchmark_id)
        found = partial.exists()
        if found:
            with _locked(self.root / f"{partial.name}.lock", wait=False):
                _remove_tree(partial)
        if not (self.root / benchmark_id).exists():
            return found
        with self._lock(benchmark_id) as (home, _):
            if not home.exists():
                return found
            trash = self._trash_path(benchmark_id)  # not the ``.old`` name: that one is restored after a crash
            home.rename(trash)
            _remove_tree(trash)
        return True

    def clear(self) -> list[str]:
        """``remove`` everything this cache holds. Returns the ids. Other files and folders are left alone."""
        ids = {entry.id for entry in self.entries()}
        for path in self.root.glob(".*.download"):
            ids.add(path.name[1 : -len(".download")])
        return [benchmark_id for benchmark_id in sorted(ids) if self.remove(benchmark_id)]

    # ------------------------------------------------------------ locking

    def _lock_path(self, benchmark_id: str) -> Path:
        return self.root / f".{benchmark_id}.lock"

    def _old_path(self, benchmark_id: str) -> Path:
        return self.root / f".{benchmark_id}.old"

    def _download_path(self, benchmark_id: str) -> Path:
        return self.root / f".{benchmark_id}.download"

    def _trash_path(self, benchmark_id: str) -> Path:
        return self.root / f".{benchmark_id}.trash"

    @contextmanager
    def _lock(self, benchmark_id: str) -> Iterator[tuple[Path, Path]]:
        """Hold the lock of one id. Yields its folder and a free staging path on the same file system."""
        home, staging, old = (
            self.root / benchmark_id,
            self.root / f".{benchmark_id}.new",
            self._old_path(benchmark_id),
        )
        with _locked(self._lock_path(benchmark_id)):
            # We hold the lock, so whatever is left here belongs to a process that died.
            if old.exists():
                if home.exists():
                    _remove_tree(old)
                else:
                    old.rename(home)
            _remove_tree(self._trash_path(benchmark_id))
            _remove_tree(staging)
            try:
                yield home, staging
            finally:
                _remove_tree(staging)

    def _swap(self, home: Path, staging: Path) -> None:
        old = self._old_path(home.name)
        if home.exists():
            home.rename(old)
        staging.rename(home)
        _remove_tree(old)


def _remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)  # removes links inside, never what they point at


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


@contextmanager
def _locked(path: Path, *, wait: bool = True) -> Iterator[None]:
    """Hold an exclusive lock between processes. The system releases it when the process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if not _acquire(handle.fileno(), wait):
            raise BenchHubError(f"another process is using {path.with_suffix('')}")
        try:
            yield
        finally:
            _release(handle.fileno())


if sys.platform == "win32":
    import msvcrt
    import time

    def _acquire(fd: int, wait: bool) -> bool:
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not wait:
                    return False
                time.sleep(0.1)

    def _release(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _acquire(fd: int, wait: bool) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _release(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
