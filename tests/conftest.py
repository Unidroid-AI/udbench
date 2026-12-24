from __future__ import annotations

from pathlib import Path

import pytest

from udbench import Cache


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cache:
    """Every test gets its own cache, so none can touch the real one."""
    for name in ("ISAAC_EVAL_BUNDLE_DIR", "UNIDROID_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNIDROID_CACHE_DIR", str(tmp_path / "cache"))
    return Cache()
