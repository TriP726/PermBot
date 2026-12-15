"""Tests for the cached, lock-tolerant JSON helpers in utils/helpers.py."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from utils import helpers


def test_cache_returns_independent_copies(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    helpers.save_json(path, {"items": [1]})
    first = helpers.load_json(path, {})
    first["items"].append(2)  # mutating a returned value must not leak into later reads
    assert helpers.load_json(path, {}) == {"items": [1]}


def test_cache_sees_external_edits(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    helpers.save_json(path, {"v": 1})
    assert helpers.load_json(path, {}) == {"v": 1}
    path.write_text(json.dumps({"v": 22}), encoding="utf-8")  # different size -> cache miss
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert helpers.load_json(path, {}) == {"v": 22}


def test_cache_forgets_deleted_files(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    helpers.save_json(path, {"v": 1})
    helpers.load_json(path, {})
    path.unlink()
    assert helpers.load_json(path, {"fresh": True}) == {"fresh": True}


def test_replace_retries_while_file_is_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError("locked by OneDrive")
        return real_replace(src, dst)

    monkeypatch.setattr(helpers.os, "replace", flaky_replace)
    monkeypatch.setattr(helpers.time, "sleep", lambda _s: None)
    path = tmp_path / "data.json"
    helpers.save_json(path, {"ok": True})
    assert calls["n"] == 3
    assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}


def test_replace_gives_up_and_cleans_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def always_locked(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(helpers.os, "replace", always_locked)
    monkeypatch.setattr(helpers.time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        helpers.save_json(tmp_path / "data.json", {"ok": True})
    assert not list(tmp_path.glob("*.tmp"))


def test_async_update_is_atomic_under_concurrency(tmp_path: Path) -> None:
    path = tmp_path / "counter.json"

    def bump(data: dict) -> None:
        data["n"] = data.get("n", 0) + 1

    async def run() -> None:
        await asyncio.gather(*(helpers.aupdate_json(path, bump, {}) for _ in range(25)))

    asyncio.run(run())
    assert helpers.load_json(path, {}) == {"n": 25}
