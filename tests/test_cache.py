from __future__ import annotations

import json
import multiprocessing
import os
import zipfile
from pathlib import Path

import pytest

import udbench.cache as cache_module
from udbench import BenchHubError, BundleError, BundleNotFound, Cache, cache_root, resolve
from udbench.archive import sha256_file
from udbench.testing import bundle_files, write_files, zip_bytes


def make_zip(tmp_path: Path, benchmark_id: str = "demo-bench", wrap: str = "", **extra: bytes) -> Path:
    path = tmp_path / f"{benchmark_id}-{len(list(tmp_path.glob('*.zip')))}.zip"
    files = bundle_files(benchmark_id) | extra
    path.write_bytes(zip_bytes({wrap + name: data for name, data in files.items()}))
    return path


def visible(cache: Cache) -> list[str]:
    return sorted(p.name for p in cache.root.iterdir() if not p.name.endswith(".lock"))


def test_add_then_resolve(tmp_path: Path, cache: Cache):
    archive = make_zip(tmp_path)
    added = cache.add("demo-bench", archive, sha256=sha256_file(archive).upper(), meta={"visibility": "public"})
    bundle = resolve("demo-bench")
    assert bundle == added and bundle.sha256 == sha256_file(archive)
    meta = json.loads((cache.root / "demo-bench/meta.json").read_text())
    assert meta["visibility"] == "public" and meta["source"] == "hosted" and meta["benchmark_id"] == "demo-bench"
    assert visible(cache) == ["demo-bench"] and archive.exists()


@pytest.mark.parametrize("wrap", ["inner/", "unpacked/", "bundle/"])
def test_a_wrapped_archive_is_stored_unwrapped(tmp_path: Path, cache: Cache, wrap: str):
    cache.add("demo-bench", make_zip(tmp_path, wrap=wrap))
    assert (cache.root / "demo-bench/bundle/manifest.yaml").is_file()
    assert cache.verify("demo-bench") == []


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_a_bundle_with_two_thumbnails_installs_and_verifies(tmp_path: Path, cache: Cache):
    archive = make_zip(tmp_path, **{"thumbnail.png": b"old"})
    with zipfile.ZipFile(archive, "a") as zf:
        zf.writestr("thumbnail.png", b"new")
    assert cache.add("demo-bench", archive).file("thumbnail.png").read_bytes() == b"new"
    assert cache.verify("demo-bench") == []


def test_add_refuses_a_wrong_hash_or_id_and_keeps_the_old_bundle(tmp_path: Path, cache: Cache):
    good = cache.add("demo-bench", make_zip(tmp_path))
    with pytest.raises(BundleError, match="expected 000"):
        cache.add("demo-bench", make_zip(tmp_path, extra=b"1"), sha256="0" * 64)
    with pytest.raises(BundleError, match="'other', not 'demo-bench'"):
        cache.add("demo-bench", make_zip(tmp_path, "other"))
    with pytest.raises(BundleError):
        cache.add("../evil", make_zip(tmp_path))
    assert resolve("demo-bench") == good and visible(cache) == ["demo-bench"]


def test_add_again_does_nothing_unless_forced(tmp_path: Path, cache: Cache):
    archive = make_zip(tmp_path)
    edited = cache.add("demo-bench", archive).file("benchmark.yaml")
    edited.write_text("edited: true\n")
    cache.add("demo-bench", archive)
    assert cache.verify("demo-bench") == ["changed: benchmark.yaml"]
    cache.add("demo-bench", archive, force=True)
    assert cache.verify("demo-bench") == []
    newer = make_zip(tmp_path, extra=b"1")
    assert cache.add("demo-bench", newer).sha256 == sha256_file(newer)


def test_verify_lists_every_kind_of_change(tmp_path: Path, cache: Cache):
    folder = cache.add("demo-bench", make_zip(tmp_path)).path
    (folder / "tasks/task_a.json").unlink()
    (folder / "tasks/task_b.json").write_text("{}")
    (folder / "new.txt").write_text("x")
    (folder / "linked").symlink_to(tmp_path)
    assert cache.verify("demo-bench") == [
        "added: linked",
        "added: new.txt",
        "changed: tasks/task_b.json",
        "missing: tasks/task_a.json",
    ]


def test_a_download_by_an_older_udcli_still_resolves(cache: Cache):
    home = cache.root / "old"
    write_files(home / "bundle" / "wrapped", bundle_files("old"))
    (home / "meta.json").write_text(json.dumps({"benchmark_id": "old", "sha256": "a" * 64}))
    bundle = resolve("old")
    assert bundle.path == (home / "bundle/wrapped").resolve() and bundle.sha256 == "a" * 64
    with pytest.raises(BenchHubError, match="bench download --force old"):
        cache.verify("old")


def test_resolve_order(tmp_path: Path, cache: Cache, monkeypatch: pytest.MonkeyPatch):
    cache.add("demo-bench", make_zip(tmp_path))
    by_env = write_files(tmp_path / "env", bundle_files())
    by_path = write_files(tmp_path / "path", bundle_files())
    assert resolve("demo-bench").path.is_relative_to(cache.root.resolve())
    monkeypatch.setenv("ISAAC_EVAL_BUNDLE_DIR", str(by_env))
    assert resolve("demo-bench").path == by_env.resolve() == resolve().path
    assert resolve("demo-bench", path=by_path).path == by_path.resolve()
    with pytest.raises(BundleError, match="'demo-bench', not 'other'"):
        resolve("other")
    monkeypatch.setenv("ISAAC_EVAL_BUNDLE_DIR", str(tmp_path / "gone"))
    with pytest.raises(BundleNotFound):  # never falls through to the cache
        resolve("demo-bench")


def test_resolve_says_how_to_get_a_missing_bundle(cache: Cache):
    with pytest.raises(BundleNotFound, match="udcli bench download nope"):
        resolve("nope")
    with pytest.raises(BundleNotFound):
        resolve()
    assert not cache.root.exists()  # looking changes nothing


def test_link(tmp_path: Path, cache: Cache):
    folder = write_files(tmp_path / "local", bundle_files("local-bench"))
    cache.link(folder)
    assert resolve("local-bench").path == folder.resolve() and resolve("local-bench").sha256 is None
    assert [(e.id, e.linked) for e in cache.entries()] == [("local-bench", True)]
    with pytest.raises(BundleError, match="remove the link first"):
        cache.add("local-bench", make_zip(tmp_path, "local-bench"))
    with pytest.raises(BenchHubError, match="linked folder"):
        cache.verify("local-bench")
    moved = folder.rename(tmp_path / "moved")
    with pytest.raises(BundleNotFound, match="which has no bundle"):
        resolve("local-bench")
    cache.link(moved)
    assert cache.remove("local-bench") and (moved / "manifest.yaml").is_file()
    cache.add("local-bench", make_zip(tmp_path, "local-bench"))
    with pytest.raises(BundleError, match="already downloaded"):
        cache.link(moved)


def test_remove(tmp_path: Path, cache: Cache):
    assert cache.remove("demo-bench") is False
    cache.add("demo-bench", make_zip(tmp_path))
    assert cache.remove("demo-bench") is True and cache.entries() == [] and visible(cache) == []


class Died(BaseException):
    pass


def test_a_crash_while_replacing_keeps_the_old_bundle(tmp_path: Path, cache: Cache, monkeypatch: pytest.MonkeyPatch):
    old = cache.add("demo-bench", make_zip(tmp_path))
    (cache.root / "demo-bench").rename(cache.root / ".demo-bench.old")  # died between the two renames
    write_files(cache.root / ".demo-bench.new", {"half": b"x"})
    assert resolve("demo-bench") == old and visible(cache) == ["demo-bench"]


def test_a_crash_while_removing_never_brings_back_half_a_bundle(
    tmp_path: Path, cache: Cache, monkeypatch: pytest.MonkeyPatch
):
    cache.add("demo-bench", make_zip(tmp_path))
    real = cache_module._remove_tree

    def die(path: Path) -> None:
        if path.name.endswith(".trash") and path.exists():
            (path / "bundle/benchmark.yaml").unlink()
            raise Died
        real(path)

    monkeypatch.setattr(cache_module, "_remove_tree", die)
    with pytest.raises(Died):
        cache.remove("demo-bench")
    monkeypatch.setattr(cache_module, "_remove_tree", real)
    with pytest.raises(BundleNotFound):
        resolve("demo-bench")
    assert visible(cache) == []


def _add(root: str, archive: str, barrier, results) -> None:
    barrier.wait()
    try:
        cache = Cache(root)
        for _ in range(5):
            cache.add("demo-bench", archive, force=True)
            assert cache.get("demo-bench") is not None
        results.put("ok")
    except BaseException as exc:
        results.put(repr(exc))


def test_processes_can_add_and_read_at_once(tmp_path: Path, cache: Cache):
    archives = [make_zip(tmp_path), make_zip(tmp_path, extra=b"1")]
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(4), context.Queue()
    jobs = [
        context.Process(target=_add, args=(str(cache.root), str(archives[i % 2]), barrier, results)) for i in range(4)
    ]
    for job in jobs:
        job.start()
    assert [results.get(timeout=60) for _ in jobs] == ["ok"] * 4
    for job in jobs:
        job.join()
    assert cache.verify("demo-bench") == [] and visible(cache) == ["demo-bench"]


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs folder permissions")
def test_a_read_only_cache_can_be_read(tmp_path: Path, cache: Cache):
    cache.add("demo-bench", make_zip(tmp_path))
    (cache.root / ".nope.lock").touch(mode=0o444)
    cache.root.chmod(0o555)
    try:
        assert resolve("demo-bench").id == "demo-bench"
        with pytest.raises(BundleNotFound):
            resolve("nope")
    finally:
        cache.root.chmod(0o755)


def test_cache_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    assert cache_root(tmp_path) == tmp_path
    monkeypatch.delenv("UNIDROID_CACHE_DIR")
    assert cache_root() == Path.home() / ".unidroid/bench-cache"
    monkeypatch.setenv("UNIDROID_HOME", str(tmp_path / "h"))
    assert cache_root() == tmp_path / "h/bench-cache"
