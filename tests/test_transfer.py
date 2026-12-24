from __future__ import annotations

import hashlib
import os
import re

import httpx
import pytest

from udbench import transfer

connect: transfer.Connect
DATA = os.urandom(1_000_003)
SHA = hashlib.sha256(DATA).hexdigest()
PART = 100_000


def get(*args, **kwargs):
    return transfer.download_file(*args, connect=connect, **kwargs)


def _info(url: str = "https://r2.test/a.zip") -> dict:
    return {"url": url, "sha256": SHA, "size_bytes": len(DATA)}


def _use(monkeypatch, handler) -> None:
    monkeypatch.setattr(transfer.time, "sleep", lambda seconds: None)
    global connect

    def connect(timeout: httpx.Timeout) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))


def _ranged(request: httpx.Request) -> httpx.Response:
    m = re.fullmatch(r"bytes=(\d+)-(\d*)", request.headers.get("Range", ""))
    if not m:
        return httpx.Response(200, content=DATA)
    start = int(m[1])
    end = int(m[2]) if m[2] else len(DATA) - 1
    return httpx.Response(206, content=DATA[start : end + 1])


def test_parallel_ranged_download(tmp_path, monkeypatch):
    seen = []
    _use(monkeypatch, lambda r: (seen.append(r.headers["Range"]), _ranged(r))[1])
    progress = []
    dest = get(
        lambda: _info(),
        _info(),
        tmp_path / "b.zip",
        part_size=PART,
        jobs=4,
        progress=lambda d, t: progress.append((d, t)),
    )
    assert dest.read_bytes() == DATA
    assert len(seen) == 11 and progress[-1] == (len(DATA), len(DATA))
    assert not list(tmp_path.glob("*.part")) and not list(tmp_path.glob("*.state"))


def test_retries_failed_parts_and_resumes_mid_part(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] % 3 == 0:
            return httpx.Response(503)
        resp = _ranged(request)
        if calls["n"] % 3 == 1 and resp.status_code == 206:  # a connection that dies halfway through the part

            class Cut(httpx.SyncByteStream):
                def __iter__(self):
                    yield resp.content[: len(resp.content) // 2]
                    raise httpx.ReadError("reset")

            return httpx.Response(206, stream=Cut())
        return resp

    _use(monkeypatch, handler)
    dest = get(lambda: _info(), _info(), tmp_path / "b.zip", part_size=PART, jobs=3, attempts=10)
    assert dest.read_bytes() == DATA


def test_expired_url_is_refreshed(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return _ranged(request) if request.url.path == "/new.zip" else httpx.Response(403)

    _use(monkeypatch, handler)
    renewed = []
    get(
        lambda: renewed.append(1) or _info("https://r2.test/new.zip"),
        _info("https://r2.test/old.zip"),
        tmp_path / "b.zip",
        part_size=PART,
        jobs=4,
    )
    assert (tmp_path / "b.zip").read_bytes() == DATA and len(renewed) == 1


def test_server_without_range_falls_back_to_one_stream(tmp_path, monkeypatch):
    _use(monkeypatch, lambda r: httpx.Response(200, content=DATA))
    get(lambda: _info(), _info(), tmp_path / "b.zip", part_size=PART)
    assert (tmp_path / "b.zip").read_bytes() == DATA


def test_second_run_skips_finished_parts(tmp_path, monkeypatch):
    dest = tmp_path / "b.zip"
    failing = {"on": True}

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.headers["Range"][6:].split("-")[0])
        if failing["on"] and start >= 5 * PART:
            return httpx.Response(500)
        return _ranged(request)

    _use(monkeypatch, handler)
    with pytest.raises(transfer.TransferError, match="run the command again to resume"):
        get(lambda: _info(), _info(), dest, part_size=PART, jobs=1, attempts=2)
    assert dest.with_name("b.zip.state").is_file() and not dest.exists()
    failing["on"] = False
    starts = []
    _use(monkeypatch, lambda r: (starts.append(int(r.headers["Range"][6:].split("-")[0])), _ranged(r))[1])
    get(lambda: _info(), _info(), dest, part_size=PART, jobs=1)
    assert min(starts) == 5 * PART and dest.read_bytes() == DATA


def test_corrupt_download_is_rejected(tmp_path, monkeypatch):
    bad = {**_info(), "sha256": "0" * 64}
    _use(monkeypatch, _ranged)
    with pytest.raises(transfer.TransferError, match="sha256 mismatch"):
        get(lambda: bad, bad, tmp_path / "b.zip", part_size=PART)
    assert not (tmp_path / "b.zip").exists() and not list(tmp_path.glob("*.part"))


def test_http_error_fails_fast(tmp_path, monkeypatch):
    _use(monkeypatch, lambda r: httpx.Response(404))
    with pytest.raises(transfer.TransferError, match="HTTP 404"):
        get(lambda: _info(), _info(), tmp_path / "b.zip", part_size=PART)


def test_upload_parts_retries_and_refreshes_expired_urls(monkeypatch, tmp_path):
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaabbbbcc")
    seen, failures = [], [1]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append((url, request.content))
        if url.endswith("/old"):
            return httpx.Response(403)
        if url.endswith("/u1") and failures:
            failures.pop()
            return httpx.Response(500)
        return httpx.Response(200, headers={"ETag": f'"etag-{request.content.decode()}"'})

    _use(monkeypatch, handler)
    done = []
    parts = transfer.upload_parts(
        archive,
        4,
        {1: "https://s.test/u1", 2: "https://s.test/old", 3: "https://s.test/u3"},
        refresh=lambda n: "https://s.test/new",
        jobs=1,
        on_part=done.append,
        connect=connect,
    )
    assert [(p["part_number"], p["etag"]) for p in parts] == [(1, "etag-aaaa"), (2, "etag-bbbb"), (3, "etag-cc")]
    assert len(done) == 3 and ("https://s.test/new", b"bbbb") in seen


def test_upload_parts_skips_stored_parts(monkeypatch, tmp_path):
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaabbbb")
    sent = []
    _use(monkeypatch, lambda r: (sent.append(r.content), httpx.Response(200, headers={"ETag": '"new"'}))[1])
    urls = {1: "https://s.test/1", 2: "https://s.test/2"}
    parts = transfer.upload_parts(archive, 4, urls, stored={1: "kept"}, connect=connect)
    assert sent == [b"bbbb"]
    assert parts == [{"part_number": 1, "etag": "kept"}, {"part_number": 2, "etag": "new"}]


def test_upload_parts_gives_up_after_the_attempts(monkeypatch, tmp_path):
    archive = tmp_path / "a.bin"
    archive.write_bytes(b"aaaa")
    _use(monkeypatch, lambda r: httpx.Response(500))
    with pytest.raises(transfer.PartUploadError, match="part 1 failed"):
        transfer.upload_parts(archive, 4, {1: "https://s.test/1"}, attempts=2, connect=connect)
