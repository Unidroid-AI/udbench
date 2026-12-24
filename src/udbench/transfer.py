# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Move one file to or from presigned storage URLs: parallel, resumable and retried. Needs the ``hub`` extra."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from .archive import sha256_file
from .errors import BenchHubError

PART_SIZE = 16 << 20
READ_SIZE = 1 << 20
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=15, read=20, write=60, pool=120)  # a stalled connection fails and retries
UPLOAD_TIMEOUT = httpx.Timeout(600)
Progress = Callable[[int, int], None]
Connect = Callable[[httpx.Timeout], httpx.Client]


def connect(timeout: httpx.Timeout) -> httpx.Client:
    """A client for presigned storage URLs. It sends no credentials: the URL carries its own."""
    return httpx.Client(timeout=timeout, follow_redirects=True)


class TransferError(BenchHubError):
    """A file could not be downloaded or uploaded."""


# ---------------------------------------------------------------- download


class _NoRange(Exception):
    """The server answered a Range request with the whole body."""


class _Stop(Exception):
    pass


class _Url:
    """The current download URL, shared by all workers; ``renew`` asks for a new one once per expiry."""

    def __init__(self, info: Mapping[str, Any], refresh: Callable[[], Mapping[str, Any]]) -> None:
        self.url: str = info["url"]
        self.gen, self._refresh, self._lock = 0, refresh, threading.Lock()

    def get(self) -> tuple[str, int]:
        with self._lock:
            return self.url, self.gen

    def renew(self, gen: int) -> None:
        with self._lock:
            if gen == self.gen:
                self.url = self._refresh()["url"]
                self.gen += 1


def _pause(failures: int) -> None:
    time.sleep(min(2**failures, 20))


class _Job:
    def __init__(
        self,
        url: _Url,
        part: Path,
        state: Path,
        info: Mapping[str, Any],
        progress: Progress | None,
        jobs: int,
        attempts: int,
        part_size: int,
        connect: Connect,
    ) -> None:
        self.url, self.part, self.state, self.info, self.connect = url, part, state, info, connect
        self.total, self.attempts, self.part_size, self.jobs = int(info["size_bytes"]), attempts, part_size, jobs
        self.progress, self.lock, self.stop = progress, threading.Lock(), threading.Event()
        self.done: set[int] = set()
        self.received = 0

    # state ---------------------------------------------------------------------------------------------
    def load_state(self) -> None:
        try:
            saved = json.loads(self.state.read_text(encoding="utf-8"))
            ok = (
                saved["sha256"] == self.info["sha256"]
                and saved["size"] == self.total
                and saved["part_size"] == self.part_size
                and self.part.stat().st_size == self.total
            )
        except (OSError, ValueError, KeyError, TypeError):
            ok = False
        if ok:
            self.done = {int(i) for i in saved["done"]}
        else:
            self.reset()
        self.received = sum(self.length(i) for i in self.done)

    def reset(self) -> None:
        self.done = set()
        self.state.unlink(missing_ok=True)
        with self.part.open("wb") as fh:
            fh.truncate(self.total)

    def save_state(self) -> None:
        tmp = self.state.with_name(self.state.name + ".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "sha256": self.info["sha256"],
                    "size": self.total,
                    "part_size": self.part_size,
                    "done": sorted(self.done),
                }
            ),
            encoding="utf-8",
        )
        tmp.replace(self.state)

    # parts ---------------------------------------------------------------------------------------------
    def count(self) -> int:
        return -(-self.total // self.part_size)

    def length(self, index: int) -> int:
        return min(self.part_size, self.total - index * self.part_size)

    def advance(self, n: int) -> None:
        with self.lock:
            self.received += n
            if self.progress:
                self.progress(self.received, self.total)

    def get_part(self, client: httpx.Client, index: int) -> None:
        start = index * self.part_size
        end = start + self.length(index) - 1
        pos, failures = start, 0
        with self.part.open("r+b") as fh:
            while pos <= end:
                if self.stop.is_set():
                    raise _Stop
                before = pos
                url, gen = self.url.get()
                try:
                    with client.stream("GET", url, headers={"Range": f"bytes={pos}-{end}"}) as resp:
                        if resp.status_code in (401, 403):  # the link expired: ask for a new one
                            self.url.renew(gen)
                        elif resp.status_code == 200:
                            raise _NoRange
                        elif resp.status_code != 206:
                            if resp.status_code < 500 and resp.status_code != 429:
                                raise TransferError(f"download failed with HTTP {resp.status_code}")
                        else:
                            fh.seek(pos)
                            for chunk in resp.iter_bytes(READ_SIZE):
                                chunk = chunk[: end + 1 - pos]
                                fh.write(chunk)
                                pos += len(chunk)
                                self.advance(len(chunk))
                                if self.stop.is_set():
                                    raise _Stop
                except httpx.HTTPError:
                    pass  # no progress below counts as a failure
                except OSError as exc:
                    raise TransferError(f"cannot write {self.part}: {exc}") from None
                if pos == before:
                    failures += 1
                    if failures >= self.attempts:
                        raise TransferError(
                            f"download stalled at byte {pos} of {self.total}; run the command again to resume"
                        )
                    _pause(failures)
                else:
                    failures = 0
        with self.lock:
            self.done.add(index)
            self.save_state()

    def run_parallel(self) -> None:
        todo = [i for i in range(self.count()) if i not in self.done]
        if not todo:
            return
        with (
            self.connect(DOWNLOAD_TIMEOUT) as client,
            ThreadPoolExecutor(max_workers=max(1, min(self.jobs, len(todo)))) as pool,
        ):
            futures = [pool.submit(self.get_part, client, i) for i in todo]
            try:
                for future in futures:
                    future.result()
            except BaseException:
                self.stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
                raise

    # single stream -------------------------------------------------------------------------------------
    def run_single(self) -> None:
        """For servers without Range support: one stream, restarted from zero when the server cannot resume."""
        self.state.unlink(missing_ok=True)
        self.received = 0
        offset, failures = 0, 0
        with self.connect(DOWNLOAD_TIMEOUT) as client:
            while offset < self.total:
                before = offset
                url, gen = self.url.get()
                try:
                    with client.stream("GET", url, headers={"Range": f"bytes={offset}-"} if offset else {}) as resp:
                        if resp.status_code in (401, 403):
                            self.url.renew(gen)
                        elif resp.status_code >= 400:
                            if resp.status_code < 500 and resp.status_code != 429:
                                raise TransferError(f"download failed with HTTP {resp.status_code}")
                        else:
                            if offset and resp.status_code != 206:
                                offset = 0
                                self.received = 0
                            with self.part.open("r+b") as fh:
                                fh.seek(offset)
                                for chunk in resp.iter_bytes(READ_SIZE):
                                    chunk = chunk[: self.total - offset]
                                    fh.write(chunk)
                                    offset += len(chunk)
                                    self.advance(len(chunk))
                except httpx.HTTPError:
                    pass
                except OSError as exc:
                    raise TransferError(f"cannot write {self.part}: {exc}") from None
                if offset == before:
                    failures += 1
                    if failures >= self.attempts:
                        raise TransferError(f"download stalled at byte {offset} of {self.total}; run the command again")
                    _pause(failures)
                else:
                    failures = 0


def download_file(
    refresh: Callable[[], Mapping[str, Any]],
    info: Mapping[str, Any],
    dest: Path,
    *,
    jobs: int = 12,
    attempts: int = 6,
    part_size: int = PART_SIZE,
    progress: Progress | None = None,
    connect: Connect = connect,
) -> Path:
    """Download ``info["url"]`` to ``dest`` (``info`` also has ``sha256`` and ``size_bytes``).

    The file is split into parts that are fetched in parallel with ``Range`` requests, straight into a preallocated
    ``<name>.part`` file. Each part retries with backoff and continues from the byte it reached; a ``<name>.state``
    file records finished parts, so calling this again resumes. When the URL expires, ``refresh()`` returns a new
    ``info``. A server that ignores ``Range`` gets one plain stream. The sha256 is checked before the file is moved
    into place.

    Raises:
        TransferError: The download failed or does not match the sha256.
    """
    part = dest.with_name(dest.name + ".part")
    job = _Job(
        _Url(info, refresh),
        part,
        dest.with_name(dest.name + ".state"),
        info,
        progress,
        jobs,
        attempts,
        part_size,
        connect,
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    job.load_state()
    if progress:
        progress(job.received, job.total)
    try:
        try:
            job.run_parallel()
        except _NoRange:
            job.reset()
            job.run_single()
    except TransferError:
        raise
    except _Stop:
        raise TransferError("download stopped") from None
    job.state.unlink(missing_ok=True)
    if sha256_file(part) != info["sha256"]:
        part.unlink(missing_ok=True)
        raise TransferError("sha256 mismatch: the downloaded file is corrupted; run the command again")
    part.replace(dest)
    return dest


# ---------------------------------------------------------------- upload


class PartUploadError(TransferError):
    def __init__(self, part: int, failure: str):
        super().__init__(f"upload of part {part} failed ({failure})")
        self.part = part
        self.failure = failure


def _put_part(
    client: httpx.Client,
    path: Path,
    number: int,
    part_size: int,
    url: str,
    attempts: int,
    refresh: Callable[[int], str] | None,
) -> dict[str, Any]:
    with path.open("rb") as fh:
        fh.seek((number - 1) * part_size)
        body = fh.read(part_size)
    for attempt in range(1, attempts + 1):
        try:
            resp = client.put(url, content=body)
            if resp.status_code < 400:
                return {"part_number": number, "etag": resp.headers.get("ETag", "").strip('"')}
            failure = f"HTTP {resp.status_code}"
            if resp.status_code in (400, 401, 403) and refresh:  # an expired URL: ask for a new one
                url = refresh(number)
        except httpx.HTTPError as exc:
            failure = type(exc).__name__
        if attempt == attempts:
            raise PartUploadError(number, failure)
        time.sleep(min(2**attempt, 20))
    raise AssertionError("unreachable")


def upload_parts(
    path: Path,
    part_size: int,
    urls: Mapping[int, str],
    *,
    stored: Mapping[int, str] | None = None,
    jobs: int = 4,
    attempts: int = 5,
    refresh: Callable[[int], str] | None = None,
    progress: Progress | None = None,
    connect: Connect = connect,
    on_part: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """PUT every part in ``urls`` that is not in ``stored`` and return all parts, sorted, for the complete call.

    ``stored`` maps part number to ETag for parts the server already holds. ``refresh(number)`` returns a new
    URL when one has expired. ``on_part`` is called with each finished part, so a caller can save it.
    Memory use is about ``jobs`` times ``part_size``.

    Raises:
        PartUploadError: A part failed ``attempts`` times. Parts that finished stay on the server.
    """
    stored = dict(stored or {})
    numbers = sorted(set(urls) | set(stored))
    parts: dict[int, dict[str, Any]] = {n: {"part_number": n, "etag": etag} for n, etag in stored.items()}
    todo = [n for n in numbers if n not in stored]
    done, total = len(parts), len(numbers)
    if progress:
        progress(done, total)
    if todo:
        with connect(UPLOAD_TIMEOUT) as client, ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            futures = [pool.submit(_put_part, client, path, n, part_size, urls[n], attempts, refresh) for n in todo]
            try:
                for future in futures:
                    part = future.result()
                    parts[part["part_number"]] = part
                    done += 1
                    if on_part:
                        on_part(part)
                    if progress:
                        progress(done, total)
            except BaseException:
                pool.shutdown(wait=True, cancel_futures=True)
                raise
    return [parts[n] for n in numbers]
