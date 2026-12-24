# udbench

Reads, checks, packs and caches Unidroid benchmark bundles. The simulator packages, `udcli`, the backend and the
validator can all use the same rules.

The base install needs only PyYAML and never opens a network connection. Downloading and uploading need the `hub` extra:
`pip install 'udbench[hub]'`. On the command line, use `udcli bench`.

```python
from udbench import resolve

bundle = resolve("franka-tabletop-v2")
bundle.path  # folder with manifest.yaml
bundle.schema  # "tabletop/2", or None when the bundle declares none
bundle.file("benchmark.yaml")  # error if it is missing or outside the bundle
```

## Where bundles are found

`resolve` uses the first of these that is set:

1. the `path` argument
2. `$ISAAC_EVAL_BUNDLE_DIR`
3. the cache: `$UNIDROID_CACHE_DIR`, else `$UNIDROID_HOME/bench-cache`, else `~/.unidroid/bench-cache`

A bundle with another id is an error that names both ids. It never falls through to the next place. The one exception:
BenchHub may list a bundle under another id than its manifest has, and a download keeps the id BenchHub uses. `bundle.id`
is then the BenchHub id and `bundle.manifest.id` the other one.

## Cache

```python
from udbench import Cache

cache = Cache()
cache.add("franka-tabletop-v2", "bundle.zip", sha256=PIN)  # check, unpack, swap in
cache.link("~/bundles/my-bench")  # use a local folder without copying it
cache.verify("franka-tabletop-v2")  # files that are missing, changed or added
cache.remove("franka-tabletop-v2")
```

Several processes can use the cache at once. An interrupted change leaves the old bundle in place.

## Download and upload

```python
from udbench.hub import download, upload

bundle = download(api, "franka-tabletop-v2", sha256=PIN)
done = upload(api, "my-bench", "private")  # done.record["state"], done.skipped
```

`api` is your own authenticated client with `get(path)` and `post(path, json=...)`, so this package never handles an API
key. Downloads are parallel, checked against the sha256 and resume after an interruption. `udbench.transfer`
has the same for single files.

## Bundle format

A folder, or a zip of one, with `manifest.yaml` at the root. It may be wrapped in one top-level folder.

| `manifest.yaml` key | Reading | Publishing |
|---|---|---|
| `id` | required | required: lowercase letters, digits and dashes, 2 to 64 characters |
| `name`, `category`, `format`, `description` | optional | required |
| `schema` | optional | optional; `tabletop/1` or `tabletop/2` for `isaac-eval` |

`format: isaac-eval` also needs `benchmark.yaml`. With `schema: tabletop/2`, every task in it needs `tasks/<task_id>.json`.

```python
from pathlib import Path

from udbench import folder_problems, pack, zip_problems

folder_problems("my-bench")  # [] when it can be published
packed = pack(Path("my-bench"), Path("out.zip"))  # .env files, caches and .git are left out: packed.skipped
zip_problems(open("out.zip", "rb"))  # the same checks, plus archive safety, without unpacking
```

Archives with links, absolute or `..` paths, encrypted files or too much content are refused before anything is written.
When an archive lists a file twice, the last one counts.

## Tests in other projects

`udbench.testing` builds small valid bundles: `bundle_files`, `write_files`, `zip_bytes`.

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy
```
