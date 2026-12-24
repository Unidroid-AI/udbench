from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from udbench import BenchHubError, BundleError, BundleNotFound, Cache, resolve, transfer
from udbench.hub import download, upload
from udbench.testing import bundle_files, write_files, zip_bytes


class FakeHub:
    """BenchHub and its storage: both the API client and the server behind the presigned URLs."""

    def __init__(self, archive: bytes = b"", benchmark_id: str = "demo-bench") -> None:
        self.archive, self.id = archive, benchmark_id
        self.calls: list[tuple[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.parts: dict[int, bytes] = {}
        self.fail_from: int | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.archive).hexdigest()

    def get(self, path: str) -> dict[str, Any]:
        assert path == f"/v1/benchmarks/{self.id}/download"
        info = {"benchmark_id": self.id, "sha256": self.sha256, "size_bytes": len(self.archive)}
        return {**info, "url": "https://r2.test/get", "source": "hosted", "visibility": "public"}

    def post(self, path: str, *, json: Any) -> dict[str, Any]:
        self.calls.append((path, json))
        if path.endswith("/complete"):
            return {"id": self.id, "state": "pending_review", "review_note": ""}
        count = -(-json["size_bytes"] // 100)
        urls = [{"part_number": n, "url": f"https://r2.test/put/{n}"} for n in range(1, count + 1)]
        return {"benchmark_id": self.id, "part_size": 100, "parts": urls}

    def connect(self, timeout: httpx.Timeout) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._serve), timeout=timeout)

    def _serve(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "PUT":
            number = int(request.url.path.rsplit("/", 1)[1])
            self.parts[number] = request.content
            return httpx.Response(200, headers={"ETag": f'"e{number}"'})
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"])
        assert match
        start, end = int(match[1]), int(match[2])
        if self.fail_from is not None and start >= self.fail_from:
            return httpx.Response(500)
        return httpx.Response(206, content=self.archive[start : end + 1])


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transfer.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(transfer.download_file, "__kwdefaults__", {**DEFAULTS, "part_size": 200, "jobs": 1})


DEFAULTS = dict(transfer.download_file.__kwdefaults__ or {})


def hidden(cache: Cache) -> list[str]:
    return [p.name for p in cache.root.iterdir() if p.name.startswith(".") and not p.name.endswith(".lock")]


def test_download_caches_and_does_not_fetch_twice(cache: Cache):
    hub, seen = FakeHub(zip_bytes(bundle_files())), []
    bundle = download(hub, "demo-bench", progress=lambda done, total: seen.append((done, total)), connect=hub.connect)
    assert bundle == resolve("demo-bench") and bundle.sha256 == hub.sha256
    assert seen[-1] == (len(hub.archive), len(hub.archive)) and hidden(cache) == []
    meta = json.loads((cache.root / "demo-bench/meta.json").read_text())
    assert (meta["source"], meta["visibility"]) == ("hosted", "public")

    before = len(hub.requests)
    assert download(hub, "demo-bench", connect=hub.connect) == bundle and len(hub.requests) == before
    download(hub, "demo-bench", force=True, connect=hub.connect)
    assert len(hub.requests) > before and hidden(cache) == []
    hub.archive = zip_bytes(bundle_files() | {"new": b"x"})
    assert download(hub, "demo-bench", connect=hub.connect).file("new").is_file()


def test_storage_never_sees_credentials():
    hub = FakeHub(zip_bytes(bundle_files()))
    download(hub, "demo-bench", connect=hub.connect)
    assert not any("authorization" in request.headers for request in hub.requests)


def test_a_cache_filled_by_an_older_udcli_is_reused(cache: Cache):
    hub = FakeHub(zip_bytes(bundle_files()))
    write_files(cache.root / "demo-bench" / "bundle", bundle_files())
    meta = {"benchmark_id": "demo-bench", "sha256": hub.sha256, "size_bytes": 1, "source": "hosted"}
    (cache.root / "demo-bench/meta.json").write_text(json.dumps(meta, indent=2))
    assert download(hub, "demo-bench", connect=hub.connect).id == "demo-bench"
    assert hub.requests == []


def test_an_interrupted_download_resumes(cache: Cache):
    hub = FakeHub(zip_bytes(bundle_files()))
    hub.fail_from = 400
    with pytest.raises(transfer.TransferError, match="run the command again to resume"):
        download(hub, "demo-bench", connect=hub.connect)
    assert hidden(cache) == [".demo-bench.download"] and cache.entries() == []
    hub.fail_from = None
    hub.requests.clear()
    download(hub, "demo-bench", connect=hub.connect)
    assert hub.requests[0].headers["Range"].startswith("bytes=400-") and hidden(cache) == []


def test_an_unfinished_download_can_be_removed(cache: Cache):
    hub = FakeHub(zip_bytes(bundle_files()))
    hub.fail_from = 400
    for clean in (lambda: cache.remove("demo-bench"), lambda: cache.clear() == ["demo-bench"]):
        with pytest.raises(transfer.TransferError):
            download(hub, "demo-bench", connect=hub.connect)
        assert clean() and hidden(cache) == []


def test_a_pinned_version_is_checked_before_the_download(cache: Cache):
    hub = FakeHub(zip_bytes(bundle_files()))
    with pytest.raises(BundleError, match="expected 000"):
        download(hub, "demo-bench", sha256="0" * 64, connect=hub.connect)
    assert hub.requests == [] and not cache.root.exists()
    download(hub, "demo-bench", sha256=hub.sha256.upper(), connect=hub.connect)


def test_benchhub_may_list_a_bundle_under_another_id(tmp_path: Path, cache: Cache):
    hub = FakeHub(zip_bytes(bundle_files("go2-v0")), "go2")
    bundle = download(hub, "go2", connect=hub.connect)
    assert bundle.id == "go2" == resolve("go2").id and bundle.manifest.id == "go2-v0"
    (tmp_path / "a.zip").write_bytes(hub.archive)
    with pytest.raises(BundleError, match="'go2-v0', not 'other'"):  # a local archive gets no such trust
        cache.add("other", tmp_path / "a.zip")


def test_an_unsafe_archive_is_refused_and_leaves_nothing(cache: Cache):
    buffer = io.BytesIO(zip_bytes(bundle_files()))
    with zipfile.ZipFile(buffer, "a") as zf:
        zf.writestr("../evil", b"x")
    hub = FakeHub(buffer.getvalue())
    with pytest.raises(BundleError, match="path traversal"):
        download(hub, "demo-bench", connect=hub.connect)
    assert hidden(cache) == [] and cache.entries() == []


def test_a_damaged_cache_entry_is_downloaded_again(cache: Cache):
    hub = FakeHub(zip_bytes(bundle_files()))
    bundle = download(hub, "demo-bench", connect=hub.connect)
    bundle.file("manifest.yaml").write_text("broken: [")
    download(hub, "demo-bench", connect=hub.connect)
    assert cache.verify("demo-bench") == []


def test_a_linked_folder_is_never_overwritten(tmp_path: Path, cache: Cache):
    cache.link(write_files(tmp_path / "mine", bundle_files()))
    hub = FakeHub(zip_bytes(bundle_files()))
    with pytest.raises(BundleError, match="remove the link first"):
        download(hub, "demo-bench", force=True, connect=hub.connect)
    assert hub.requests == []


def test_two_downloads_at_once_fetch_once(cache: Cache):
    hub, results = FakeHub(zip_bytes(bundle_files())), []
    barrier = threading.Barrier(3)

    def work() -> None:
        barrier.wait()
        results.append(download(hub, "demo-bench", connect=hub.connect))

    threads = [threading.Thread(target=work) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(results) == 3 and len(hub.requests) == -(-len(hub.archive) // 200)


def test_remove_refuses_while_a_download_runs(cache: Cache):
    with cache.downloading("demo-bench"):
        with pytest.raises(BenchHubError, match="another process"):
            cache.remove("demo-bench")


def test_clear_leaves_other_folders_alone(tmp_path: Path, cache: Cache):
    (tmp_path / "a.zip").write_bytes(zip_bytes(bundle_files()))
    cache.add("demo-bench", tmp_path / "a.zip")
    (cache.root / "holiday-photos").mkdir()
    assert cache.clear() == ["demo-bench"] and (cache.root / "holiday-photos").is_dir()


def test_upload(tmp_path: Path):
    hub = FakeHub()
    folder = write_files(tmp_path / "b", bundle_files() | {".env": b"KEY=1"})
    with (folder / "manifest.yaml").open("a") as fh:
        fh.write("created: 2026-01-01\n")
    (tmp_path / "Cover.PNG").write_bytes(b"png")
    done = upload(hub, folder, "private", thumbnail=tmp_path / "Cover.PNG", connect=hub.connect)
    assert done.record["state"] == "pending_review" and done.skipped == (".env",)

    (_, request), (path, complete) = hub.calls
    archive = b"".join(hub.parts[n] for n in sorted(hub.parts))
    assert request["sha256"] == hashlib.sha256(archive).hexdigest() and request["size_bytes"] == len(archive)
    assert request["visibility"] == "private" and request["manifest"]["created"] == "2026-01-01"
    assert request["manifest"]["thumbnail"] == "thumbnail.png"
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert set(zf.namelist()) == {*bundle_files(), "thumbnail.png"}
    assert path == "/v1/benchmarks/uploads/demo-bench/complete"
    assert complete["parts"][0] == {"part_number": 1, "etag": "e1"}


def test_upload_sends_nothing_when_benchhub_would_refuse(tmp_path: Path):
    hub, folder = FakeHub(), write_files(tmp_path / "b", bundle_files())
    (folder / "link").symlink_to(tmp_path)
    with pytest.raises(BundleError, match="link or special file"):
        upload(hub, folder, "private", connect=hub.connect)
    (folder / "link").unlink()
    (folder / "benchmark.yaml").unlink()
    with pytest.raises(BundleError, match=r"must contain benchmark\.yaml"):
        upload(hub, folder, "private", connect=hub.connect)
    with pytest.raises(BundleError, match=r"manifest\.yaml"):
        upload(hub, tmp_path / "nothing", "private", connect=hub.connect)
    assert hub.calls == [] and hub.requests == []


def test_a_missing_bundle_is_still_missing(cache: Cache):
    with pytest.raises(BundleNotFound):
        resolve("demo-bench")
