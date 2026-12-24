from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from udbench import Bundle, BundleError, BundleNotFound, folder_problems
from udbench.bundle import MAX_YAML_BYTES, Manifest, check_id, root_prefix
from udbench.testing import bundle_files, write_files


def test_open_reads_the_manifest(tmp_path: Path):
    bundle = Bundle.open(write_files(tmp_path, bundle_files("demo-bench")))
    assert (bundle.id, bundle.schema, bundle.manifest.format) == ("demo-bench", "tabletop/2", "isaac-eval")
    assert bundle.path == tmp_path.resolve() and bundle.sha256 is None
    assert bundle.file("tasks/task_a.json").is_file()


def test_open_finds_a_wrapped_bundle(tmp_path: Path):
    write_files(tmp_path / "inner", bundle_files())
    (tmp_path / "__MACOSX").mkdir()
    (tmp_path / "notes.txt").write_text("x")
    assert Bundle.open(tmp_path).path == (tmp_path / "inner").resolve()
    (tmp_path / "second").mkdir()
    with pytest.raises(BundleNotFound):
        Bundle.open(tmp_path)


def test_open_names_both_ids_on_a_mismatch(tmp_path: Path):
    write_files(tmp_path, bundle_files("one"))
    with pytest.raises(BundleError, match="'one', not 'two'"):
        Bundle.open(tmp_path, expected_id="two")


def test_an_old_bundle_declares_no_format_or_schema(tmp_path: Path):
    (tmp_path / "manifest.yaml").write_text("id: franka-tabletop-rl-v0\nversion: 1.0.0\n")
    bundle = Bundle.open(tmp_path)
    assert bundle.schema is None and bundle.manifest.format == ""


@pytest.mark.parametrize(
    "text",
    ["foo: 1\n", "- a\n", "a: [\n", "", "id: ../x\n", "id: a/b\n", "id: x\nscenes: 3\n", "d: 2024-99-99\n"],
)
def test_bad_manifests_are_refused(tmp_path: Path, text: str):
    (tmp_path / "manifest.yaml").write_text(text)
    with pytest.raises(BundleError):
        Bundle.open(tmp_path)


def test_a_huge_or_deeply_nested_manifest_is_refused(tmp_path: Path):
    for text in ("id: x\nd: " + "a" * MAX_YAML_BYTES, "id: x\nd: " + "[" * 50_000):
        (tmp_path / "manifest.yaml").write_text(text)
        with pytest.raises(BundleError):
            Bundle.open(tmp_path)


@pytest.mark.parametrize("bad", ["", ".", "..", ".hidden", "a/b", "a\\b", "a..b", "a b", "c:x", "x\n", None, 3])
def test_unsafe_ids(bad: object):
    with pytest.raises(BundleError):
        check_id(bad)


@pytest.mark.parametrize("bad", ["", "../x", "tasks/../../x", "/etc/passwd", "c:/x", "tasks\\a.json"])
def test_file_refuses_paths_outside_the_bundle(tmp_path: Path, bad: str):
    bundle = Bundle.open(write_files(tmp_path, bundle_files()))
    with pytest.raises(BundleError):
        bundle.file(bad)
    with pytest.raises(BundleNotFound, match=r"has no tasks/nope\.json"):
        bundle.file("tasks/nope.json")


def test_scene_names():
    presets = {"id": "x", "preset_scenes": [{"scene_id": 0}], "scenes": [{"scene_id": "all"}]}
    assert Manifest.from_mapping(presets).scenes == ("0",)
    assert Manifest.from_mapping({"id": "x", "scenes": [{"name": "a"}]}).scenes == ("a",)


@pytest.mark.parametrize(
    "names, prefix",
    [
        (["manifest.yaml", "a/b"], ""),
        (["w/manifest.yaml", "README", "__MACOSX/w/x"], "w/"),
        (["w/manifest.yaml", "v/x"], None),
        (["w/x/manifest.yaml"], None),
        ([], None),
    ],
)
def test_root_prefix(names: list[str], prefix: str | None):
    assert root_prefix(names) == prefix


def test_folder_problems(tmp_path: Path):
    files = bundle_files()
    write_files(tmp_path / "ok", files)
    assert folder_problems(tmp_path / "ok") == []

    def broken(folder_name: str, **changes: object) -> str:
        header = yaml.safe_load(files["manifest.yaml"]) | changes
        header = {k: v for k, v in header.items() if v is not None}
        folder = write_files(tmp_path / folder_name, files | {"manifest.yaml": yaml.safe_dump(header).encode()})
        return "; ".join(folder_problems(folder))

    assert "missing: name, category" in broken("a", name=None, category=None)
    assert "lowercase" in broken("b", id="Demo_Bench")
    assert "known: tabletop/1, tabletop/2" in broken("c", schema="tabletop/9")
    assert "format must be a string" in broken("d", format=3)

    lost = write_files(tmp_path / "lost", files)
    (lost / "tasks/task_b.json").unlink()
    assert "without a file in tasks/: task_b" in folder_problems(lost)[0]
