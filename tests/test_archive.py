from __future__ import annotations

import errno
import io
import os
import struct
import zipfile
from pathlib import Path

import pytest

import udbench.archive as archive_module
from udbench import BundleError, BundleNotFound, Limits, extract, pack, zip_problems
from udbench.testing import bundle_files, write_files, zip_bytes

BASE = bundle_files()


def raw_zip(entries: list[tuple[str | zipfile.ZipInfo, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in [*BASE.items(), *entries]:
            zf.writestr(name, data)
    return buffer.getvalue()


def special(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = mode << 16
    return info


def named(name: str) -> zipfile.ZipInfo:
    """Keeps characters that ZipInfo would clean up."""
    info = zipfile.ZipInfo("x")
    info.filename = name
    return info


def encrypted() -> bytes:
    data = bytearray(raw_zip([("secret.bin", b"x")]))
    at = data.rfind(b"PK\x01\x02")
    data[at + 8] |= 1
    return bytes(data)


def lying_size() -> bytes:
    """A deflated file whose directory entry claims one byte."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in BASE.items():
            zf.writestr(name, data)
        zf.writestr("bomb", bytes(1 << 20))
    data = bytearray(buffer.getvalue())
    at = data.rfind(b"PK\x01\x02")
    struct.pack_into("<I", data, at + 24, 1)
    return bytes(data)


ATTACKS = {
    "parent": (raw_zip([("../evil", b"x")]), "path traversal"),
    "deep parent": (raw_zip([("a/../../evil", b"x")]), "path traversal"),
    "inner parent": (raw_zip([("a/../b", b"x")]), "path traversal"),
    "absolute": (raw_zip([("/abs", b"x")]), "unsafe path"),
    "drive": (raw_zip([("c:/x", b"x")]), "unsafe path"),
    "drive relative": (raw_zip([("C:x", b"x")]), "unsafe path"),
    "backslash": (raw_zip([(named("a\\..\\b"), b"x")]), "unsafe path"),
    "nul": (raw_zip([(named("ok\0/../../evil"), b"x")]), "unsafe path"),
    "empty part": (raw_zip([("a//b", b"x")]), "unsafe path"),
    "dot part": (raw_zip([("a/./b", b"x")]), "unsafe path"),
    "symlink": (raw_zip([(special("link", 0o120777), b"/etc/passwd")]), "symlink"),
    "fifo": (raw_zip([(special("pipe", 0o010644), b"")]), "special file"),
    "encrypted": (encrypted(), "encrypted"),
    "file and folder": (raw_zip([("a", b"x"), ("a/b", b"x")]), "both a file and a folder"),
}


@pytest.mark.parametrize("name", ATTACKS)
def test_attacks_are_refused_before_anything_is_written(tmp_path: Path, name: str):
    data, expected = ATTACKS[name]
    assert expected in zip_problems(io.BytesIO(data))[0]
    (tmp_path / "a.zip").write_bytes(data)
    with pytest.raises(BundleError, match=expected):
        extract(tmp_path / "a.zip", tmp_path / "out" / "deep")
    assert [p.name for p in tmp_path.rglob("*")] == ["a.zip", "out"] or not list((tmp_path / "out").iterdir())


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_the_last_copy_of_a_file_counts_everywhere(tmp_path: Path):
    """Published bundles hold two thumbnails. The check and the unpacked bundle must agree on which file they mean."""
    data = raw_zip([("thumbnail.png", b"old"), ("thumbnail.png", b"new"), ("manifest.yaml", b"id: last\n")])
    (tmp_path / "a.zip").write_bytes(data)
    assert zip_problems(io.BytesIO(data), expected_id="last") == []
    assert "'last' must equal" in zip_problems(io.BytesIO(data), expected_id="demo-bench")[0]
    records = extract(tmp_path / "a.zip", tmp_path / "out")
    assert (tmp_path / "out/thumbnail.png").read_bytes() == b"new" and records["thumbnail.png"].size == 3
    assert (tmp_path / "out/manifest.yaml").read_bytes() == b"id: last\n"


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_a_hidden_copy_is_still_checked():
    link = special("thumbnail.png", 0o120777)
    assert "symlink" in zip_problems(io.BytesIO(raw_zip([(link, b"/etc/passwd"), ("thumbnail.png", b"x")])))[0]


@pytest.mark.parametrize("data", [b"", b"not a zip", b"PK\x05\x06", b"PK\x05\x06" + b"\0" * 18])
def test_garbage(tmp_path: Path, data: bytes):
    assert zip_problems(io.BytesIO(data))
    if len(data) < 22:
        (tmp_path / "g.zip").write_bytes(data)
        with pytest.raises(BundleError):
            extract(tmp_path / "g.zip", tmp_path / "out")
        assert not (tmp_path / "out").exists()


def test_damaged_content_leaves_nothing_behind(tmp_path: Path):
    data = bytearray(raw_zip([("big", b"A" * 1000)]))
    data[data.find(b"A" * 1000) + 5] ^= 1
    (tmp_path / "d.zip").write_bytes(data)
    with pytest.raises(BundleError, match="not a readable zip"):
        extract(tmp_path / "d.zip", tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_limits(tmp_path: Path):
    data = zip_bytes(BASE)
    count, unpacked = len(BASE), sum(map(len, BASE.values()))
    fits = Limits(files=count, unpacked_bytes=unpacked)
    assert zip_problems(io.BytesIO(data), limits=fits) == []
    assert "more than" in zip_problems(io.BytesIO(data), limits=Limits(files=count - 1))[0]
    assert "size limit" in zip_problems(io.BytesIO(data), limits=Limits(unpacked_bytes=unpacked - 1))[0]
    assert "directory is too large" in zip_problems(io.BytesIO(data), limits=Limits(directory_bytes=10))[0]


def test_a_false_size_does_not_get_past_the_limit(tmp_path: Path):
    (tmp_path / "bomb.zip").write_bytes(lying_size())
    with pytest.raises(BundleError):
        extract(tmp_path / "bomb.zip", tmp_path / "out", limits=Limits(unpacked_bytes=1 << 16))
    assert not (tmp_path / "out").exists()


def zip64(data: bytes, *, hide: bool = False) -> bytes:
    """The archive with a zip64 end record. ``hide``: the classic record claims an empty archive instead."""
    at = data.rfind(b"PK\x05\x06")
    _, _, _, per_disk, total, size, offset, _ = struct.unpack_from("<4sHHHHIIH", data, at)
    record = struct.pack("<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, per_disk, total, size, offset)
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, at, 1)
    fields = (0, 0, 0, 0, 0, 0, 0) if hide else (0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    return data[:at] + record + locator + struct.pack("<4sHHHHIIH", b"PK\x05\x06", *fields)


def test_zip64_counts_are_checked_before_opening(monkeypatch: pytest.MonkeyPatch):
    data = zip_bytes(BASE)
    assert zip_problems(io.BytesIO(zip64(data))) == []

    def opened(*args: object, **kwargs: object) -> None:
        raise AssertionError("the archive was opened")

    monkeypatch.setattr(zipfile, "ZipFile", opened)
    few = Limits(files=len(BASE) - 1)
    for archive in (data, zip64(data), zip64(data, hide=True)):
        assert "more than" in zip_problems(io.BytesIO(archive), limits=few)[0]


def test_content_checks_run_on_the_zip():
    def problem(files: dict[str, bytes], **kwargs: str) -> str:
        return "; ".join(zip_problems(io.BytesIO(zip_bytes(files)), **kwargs))

    assert problem(BASE) == ""
    assert problem({f"w/{k}": v for k, v in BASE.items()}) == ""
    assert "must equal the benchmark id 'other'" in problem(BASE, expected_id="other")
    assert "manifest.yaml at the root" in problem({"a.json": b"{}"})
    only = {"manifest.yaml": b"id: x\n"}
    assert problem(only) == "" and problem(only, format="libero") == ""
    assert "must contain benchmark.yaml" in problem(only, format="Isaac-Eval")


def test_extract_returns_records_and_plain_modes(tmp_path: Path):
    data = raw_zip([(special("run.sh", 0o104777), b"#!"), ("empty/", b"")])
    (tmp_path / "a.zip").write_bytes(data)
    records = extract(tmp_path / "a.zip", tmp_path / "out")
    assert set(records) == {*BASE, "run.sh"} and records["run.sh"].size == 2
    assert (tmp_path / "out/empty").is_dir()
    if os.name == "posix":
        assert (tmp_path / "out/run.sh").stat().st_mode & 0o7777 == 0o644


def test_pack_is_repeatable_and_leaves_out_secrets(tmp_path: Path):
    junk = {
        ".env": b"KEY=1",
        ".env.local": b"K",
        "a/__pycache__/x.pyc": b"x",
        ".git/config": b"x",
        ".DS_Store": b"x",
    }
    one = write_files(tmp_path / "one", BASE | junk)
    two = write_files(tmp_path / "two", dict(reversed(BASE.items())))
    os.utime(two / "manifest.yaml", (1, 1))
    first, second = pack(one, tmp_path / "1.zip"), pack(two, tmp_path / "2.zip")
    assert first.sha256 == second.sha256 and second.skipped == ()
    assert set(first.skipped) == {".env", ".env.local", "a/__pycache__/", ".git/", ".DS_Store"}
    with zipfile.ZipFile(first.path) as zf:
        assert set(zf.namelist()) == set(BASE)
    with first.path.open("rb") as fp:
        assert zip_problems(fp) == []


def test_pack_refuses_links_and_writing_into_the_bundle(tmp_path: Path):
    folder = write_files(tmp_path / "b", BASE)
    with pytest.raises(BundleError, match="inside the bundle"):
        pack(folder, folder / "out.zip")
    with pytest.raises(BundleNotFound):
        pack(tmp_path / "nothing", tmp_path / "o.zip")
    for target in (folder / "manifest.yaml", tmp_path):
        link = folder / "link"
        link.symlink_to(target)
        with pytest.raises(BundleError, match="link or special file"):
            pack(folder, tmp_path / "o.zip")
        link.unlink()
    assert not (tmp_path / "o.zip").exists()


def test_pack_extra_files(tmp_path: Path):
    folder = write_files(tmp_path / "b", BASE)
    (tmp_path / "LICENSE").write_text("mine")
    packed = pack(folder, tmp_path / "o.zip", extra={"LICENSE": tmp_path / "LICENSE"})
    with zipfile.ZipFile(packed.path) as zf:
        assert zf.read("LICENSE") == b"mine"


def damaged(field: int, value: int) -> bytes:
    """The good archive with one 32-bit field of its first directory entry, or of its end record, overwritten."""
    data = bytearray(zip_bytes(BASE))
    start = data.find(b"PK\x01\x02") if field >= 0 else len(data)
    struct.pack_into("<I", data, start + field, value)
    return bytes(data)


def test_offsets_outside_the_file_are_damage_not_a_crash(tmp_path: Path):
    archive = tmp_path / "d.zip"
    archive.write_bytes(damaged(-6, 0x7FFFFFF0))  # the directory "starts" far behind the end
    for _ in range(2):
        with archive.open("rb") as fp:  # a real file and a BytesIO fail in different ways
            assert "not a readable zip" in zip_problems(fp)[0]
        assert "not a readable zip" in zip_problems(io.BytesIO(archive.read_bytes()))[0]
        with pytest.raises(BundleError, match="not a readable zip"):
            extract(archive, tmp_path / "out")
        archive.write_bytes(damaged(42, 0x7FFFFFF0))  # the first file does


def test_a_yaml_file_that_claims_to_be_huge_is_refused():
    assert "manifest.yaml is larger than 2 MiB" in zip_problems(io.BytesIO(damaged(24, 3 << 20)))[0]


def test_a_full_disk_is_not_blamed_on_the_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "a.zip").write_bytes(zip_bytes(BASE))

    def full(*args: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(archive_module, "_extract_file", full)
    with pytest.raises(OSError, match="No space left") as caught:
        extract(tmp_path / "a.zip", tmp_path / "out")
    assert not isinstance(caught.value, BundleError) and not (tmp_path / "out").exists()
