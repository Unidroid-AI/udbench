# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Bundle zips: check one without unpacking it, unpack it safely, and pack a folder.

Archives come from other people. Everything here treats them as hostile until checked.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import struct
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .bundle import (
    MANIFEST,
    MAX_YAML_BYTES,
    NO_MANIFEST,
    find_root,
    publish_problems,
    read_yaml_mapping,
    root_prefix,
)
from .errors import BenchHubError, BundleError, BundleNotFound
from .formats import content_problems

CHUNK = 1 << 20

SKIPPED_FOLDERS = frozenset({".git", ".hg", ".svn", ".venv", "venv", "__pycache__", "__MACOSX"})
SKIPPED_FILES = frozenset({".DS_Store", ".env", ".unidroid-verified", ".unidroid-meta.json"})
SKIPPED_SUFFIXES = frozenset({".pyc", ".pyo"})

_EOCD, _LOCATOR, _EOCD64 = b"PK\x05\x06", b"PK\x06\x07", b"PK\x06\x06"
_EOCD_SIZE, _LOCATOR_SIZE, _EOCD64_SIZE, _MAX_COMMENT = 22, 20, 56, 0xFFFF


@dataclass(frozen=True)
class Limits:
    files: int = 200_000
    unpacked_bytes: int = 20 << 30
    directory_bytes: int = 64 << 20
    """``zipfile`` reads the whole directory into memory when it opens an archive."""


LIMITS = Limits()


@dataclass(frozen=True)
class FileRecord:
    size: int
    sha256: str


@dataclass(frozen=True)
class Packed:
    path: Path
    sha256: str
    size_bytes: int
    skipped: tuple[str, ...]
    """Files and folders that were left out, so the caller can say so."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- checking


@contextmanager
def _damage_is_a_bundle_error() -> Iterator[None]:
    """Turn what zipfile raises for a damaged or unsupported archive into ``BundleError``."""
    try:
        yield
    except BenchHubError:
        raise
    except (zipfile.BadZipFile, RuntimeError, EOFError, ValueError, zlib.error, struct.error) as exc:
        raise BundleError(f"bundle is not a readable zip: {str(exc)[:200]}") from None
    except OSError as exc:  # EINVAL: an offset outside the file. A full disk is not the archive's fault.
        if exc.errno != errno.EINVAL:
            raise
        raise BundleError(f"bundle is not a readable zip: {exc.strerror}") from None


def _directory_problem(fp: BinaryIO, limits: Limits) -> str | None:
    """Check the size of the zip's directory from its end records, before ``zipfile`` loads it.

    ``zipfile`` follows a zip64 record whenever its locator is there, even if the classic record looks complete, and
    versions differ in where they look for it. So every record that could be used has to be within the limits.
    """
    fp.seek(0, os.SEEK_END)
    end = fp.tell()
    start = max(0, end - (_EOCD_SIZE + _LOCATOR_SIZE + _MAX_COMMENT))
    fp.seek(start)
    tail = fp.read(end - start)
    at = len(tail) - _EOCD_SIZE  # as zipfile does: a record without a comment wins over a signature found later
    if at < 0 or tail[at : at + 4] != _EOCD or tail[-2:] != b"\0\0":
        at = tail.rfind(_EOCD)
    if at < 0 or len(tail) < at + _EOCD_SIZE:
        return "bundle is not a valid zip"
    records = [struct.unpack_from("<HI", tail, at + 10)]
    locator = at - _LOCATOR_SIZE
    if locator >= 0 and tail[locator : locator + 4] == _LOCATOR:
        for offset in (struct.unpack_from("<Q", tail, locator + 8)[0], start + locator - _EOCD64_SIZE):
            if 0 <= offset <= end - _EOCD64_SIZE:
                fp.seek(offset)
                record = fp.read(_EOCD64_SIZE)
                if record[:4] == _EOCD64:
                    records.append(struct.unpack_from("<QQ", record, 32))
        if len(records) > 1 and records[0] == (0xFFFF, 0xFFFFFFFF):
            del records[0]  # placeholders that say "see the zip64 record"
    if any(count > limits.files for count, _ in records):
        return f"bundle has more than {limits.files} files"
    if any(size > limits.directory_bytes for _, size in records):
        return "bundle directory is too large"
    return None


def _member_problem(info: zipfile.ZipInfo) -> str | None:
    name = info.orig_filename  # as stored: zipfile cuts the name at a NUL and rewrites separators on Windows
    if not name or name.startswith("/") or "\\" in name or "\0" in name or name[1:2] == ":":
        return f"unsafe path in archive: {name!r}"
    parts = name.removesuffix("/").split("/")
    if ".." in parts:
        return f"path traversal in archive: {name!r}"
    if "" in parts or "." in parts:
        return f"unsafe path in archive: {name!r}"
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
        return f"archive contains a symlink or special file: {name!r}"
    if info.flag_bits & 0x1:
        return f"archive contains an encrypted file: {name!r}"
    return None


def _members_problem(infos: list[zipfile.ZipInfo], limits: Limits) -> str | None:
    """Why it is unsafe to unpack these entries, else None."""
    if len(infos) > limits.files:
        return f"bundle has more than {limits.files} files"
    files: set[str] = set()
    folders: set[str] = set()
    for info in infos:
        problem = _member_problem(info)
        if problem is not None:
            return problem
        name = info.filename.removesuffix("/")
        if info.is_dir():
            folders.add(name)
        else:
            files.add(name)
        folders.update(str(parent) for parent in PurePosixPath(name).parents)
    clash = files & folders
    if clash:
        return f"archive uses a path as both a file and a folder: {min(clash)!r}"
    if sum(info.file_size for info in infos) > limits.unpacked_bytes:
        return "archive expands past the size limit"
    return None


def zip_problems(
    fp: BinaryIO, *, expected_id: str | None = None, format: str | None = None, limits: Limits = LIMITS
) -> list[str]:
    """Why the zip in ``fp`` cannot be published, without unpacking it. Empty when it can.

    ``fp`` only has to read and seek, so a server can pass one that does ranged requests: just the end record, the
    directory, ``manifest.yaml`` and ``benchmark.yaml`` are read. ``expected_id`` and ``format`` are explained in
    ``formats.content_problems``.
    """
    try:
        with _damage_is_a_bundle_error():
            return _zip_problems(fp, expected_id, format, limits)
    except BundleError as exc:
        return [str(exc)]


def _zip_problems(fp: BinaryIO, expected_id: str | None, format: str | None, limits: Limits) -> list[str]:
    problem = _directory_problem(fp, limits)
    if problem is not None:
        return [problem]
    with zipfile.ZipFile(fp) as zf:
        infos = zf.infolist()
        problem = _members_problem(infos, limits)
        if problem is not None:
            return [problem]
        files = [info.filename for info in infos if not info.is_dir()]
        prefix = root_prefix(info.filename for info in infos)  # an empty second folder counts, as on disk
        if prefix is None:
            return [NO_MANIFEST]

        def read(name: str) -> bytes:
            if zf.getinfo(prefix + name).file_size > MAX_YAML_BYTES:
                raise BundleError(f"{name} is larger than {MAX_YAML_BYTES >> 20} MiB")
            with zf.open(prefix + name) as member:
                return member.read(MAX_YAML_BYTES + 1)

        names = {name[len(prefix) :] for name in files if name.startswith(prefix)}
        return content_problems(names, read, expected_id=expected_id, format=format)


# ---------------------------------------------------------------- unpacking


def extract(archive: Path, target: Path, *, limits: Limits = LIMITS) -> dict[str, FileRecord]:
    """Unpack ``archive`` into the new folder ``target``. Returns the size and sha256 of every file.

    Nothing is written before every entry has been checked, and ``target`` is removed again when unpacking fails.
    When the archive lists a file twice, the last one counts, as for ``zip_problems`` and ``zipfile`` itself. Bundles
    that were uploaded by udcli before 0.8 with ``--thumbnail`` can hold two thumbnails.
    Modes in the archive are ignored: files are 0644 and folders 0755.

    Raises:
        BundleError: The archive is damaged or unsafe.
    """
    records: dict[str, FileRecord] = {}
    target.mkdir(parents=True)
    try:
        with _damage_is_a_bundle_error(), archive.open("rb") as fp:
            problem = _directory_problem(fp, limits)
            if problem is not None:
                raise BundleError(problem)
            with zipfile.ZipFile(fp) as zf:
                infos = zf.infolist()
                problem = _members_problem(infos, limits)
                if problem is not None:
                    raise BundleError(problem)
                left = limits.unpacked_bytes
                for info in {info.filename: info for info in infos}.values():
                    path = target.joinpath(*info.filename.removesuffix("/").split("/"))
                    if info.is_dir():
                        path.mkdir(parents=True, exist_ok=True)
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    record = _extract_file(zf, info, path, left)
                    left -= record.size
                    records[info.filename] = record
        for parent, _, names in os.walk(target):
            os.chmod(parent, 0o755)
            for name in names:
                os.chmod(os.path.join(parent, name), 0o644)
    except (FileExistsError, NotADirectoryError):
        shutil.rmtree(target, ignore_errors=True)
        raise BundleError("archive has paths that this file system cannot tell apart") from None
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return records


def _extract_file(zf: zipfile.ZipFile, info: zipfile.ZipInfo, path: Path, left: int) -> FileRecord:
    digest, size = hashlib.sha256(), 0
    with zf.open(info) as src, path.open("xb") as out:
        while chunk := src.read(CHUNK):
            size += len(chunk)
            if size > left:  # the sizes in the directory are only a claim
                raise BundleError("archive expands past the size limit")
            digest.update(chunk)
            out.write(chunk)
    return FileRecord(size, digest.hexdigest())


# ---------------------------------------------------------------- packing


def folder_problems(folder: str | Path) -> list[str]:
    """Why BenchHub would refuse this folder. Empty when it can be packed and uploaded."""
    root = find_root(Path(folder).expanduser().resolve())
    if root is None:
        return [NO_MANIFEST]
    try:
        problems = publish_problems(read_yaml_mapping(root / MANIFEST))
        files, _ = _pack_list(root)
    except BundleError as exc:
        return [str(exc)]
    return problems or content_problems(files, lambda name: files[name].read_bytes())


def pack(folder: Path, out: Path, *, extra: Mapping[str, Path] | None = None) -> Packed:
    """Zip a bundle folder with ``manifest.yaml`` at the root of the archive.

    Version control, virtual environments, caches and ``.env`` files are left out and reported. File times, modes and
    order do not matter: the same content gives the same sha256 with the same zlib. ``extra`` maps paths in the
    archive to files elsewhere, and replaces files of the folder.

    Raises:
        BundleNotFound: ``folder`` holds no bundle.
        BundleError: The folder contains a link or a special file, or ``out`` lies inside it.
    """
    root = find_root(folder.expanduser().resolve())
    if root is None:
        raise BundleNotFound(f"no bundle in {folder}: {NO_MANIFEST}")
    if out.resolve().is_relative_to(root):
        raise BundleError(f"cannot write {out} inside the bundle it is made from")
    files, skipped = _pack_list(root)
    files.update(extra or {})
    try:
        with zipfile.ZipFile(out, "w") as zf:
            for name in sorted(files):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                info.file_size = files[name].stat().st_size  # tells zipfile when zip64 is needed
                with files[name].open("rb") as src, zf.open(info, "w") as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return Packed(out, sha256_file(out), out.stat().st_size, tuple(skipped))


def _pack_list(root: Path) -> tuple[dict[str, Path], list[str]]:
    """The files to pack by archive path, and what is left out."""
    files: dict[str, Path] = {}
    skipped: list[str] = []
    for parent, folders, names in os.walk(root):
        base = Path(parent)
        for name in sorted(folders):
            if name in SKIPPED_FOLDERS:
                skipped.append((base / name).relative_to(root).as_posix() + "/")
        folders[:] = [name for name in folders if name not in SKIPPED_FOLDERS]
        for name in [*folders, *names]:
            path = base / name
            relative = path.relative_to(root).as_posix()
            if name in names and _is_skipped(name):
                skipped.append(relative)
                continue
            mode = path.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise BundleError(f"{relative} is a link or special file; put a copy of the file in the bundle")
            if stat.S_ISREG(mode):
                files[relative] = path
    return files, sorted(skipped)


def _is_skipped(name: str) -> bool:
    return name in SKIPPED_FILES or name.startswith(".env.") or Path(name).suffix in SKIPPED_SUFFIXES
