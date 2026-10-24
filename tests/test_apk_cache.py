import hashlib
import threading
import time
from pathlib import Path

import pytest

from sword.sources import cache as cache_mod
from sword.sources.apk import ApkInfo
from sword.sources.cache import ApkCache


@pytest.fixture
def fake_info(monkeypatch):
    """apk_info reads 'package|version' from the file text instead of a real manifest."""

    def info(path: Path) -> ApkInfo:
        from sword.sources.models import SourceError

        try:
            package, version = path.read_text().split("|")
        except ValueError as e:
            raise SourceError("unreadable") from e
        return ApkInfo(package, version)

    monkeypatch.setattr(cache_mod, "apk_info", info)


def make(tmp_path: Path, version: str, package: str = "org.x", name: str | None = None) -> Path:
    p = tmp_path / "src" / (name or f"{version.replace('/', '_')}.apk")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"{package}|{version}")
    return p


@pytest.fixture
def cache(tmp_path, fake_info):
    return ApkCache(tmp_path / "cache" / "apk")


def test_store_and_get_exact_abi_then_universal(cache, tmp_path):
    cache.store("app", "universal", make(tmp_path, "1.0"), "http://u/1")
    e = cache.store("app", "arm64-v8a", make(tmp_path, "1.0"), "http://u/2")
    assert e.version == "1.0" and e.abi == "arm64-v8a" and e.path.name == "1.0__arm64-v8a.apk"
    assert e.sha256 == hashlib.sha256(e.path.read_bytes()).hexdigest() and e.size == e.path.stat().st_size
    assert cache.get("app", "1.0", "arm64-v8a").source_url == "http://u/2"
    assert cache.get("app", "1.0", "armeabi-v7a").abi == "universal"
    assert cache.get("app", "2.0", "universal") is None
    # re-storing replaces the entry
    cache.store("app", "universal", make(tmp_path, "1.0"), "http://u/3")
    assert len(cache.entries("app")) == 2
    assert cache.get("app", "1.0", "universal").source_url == "http://u/3"


def test_entries_order_by_version(cache, tmp_path):
    for v in ("1.9", "1.10", "1.2"):
        cache.store("app", "universal", make(tmp_path, v), "")
    assert [e.version for e in cache.entries("app")] == ["1.10", "1.9", "1.2"]


def test_entries_order_falls_back_to_downloaded_at(cache, tmp_path):
    cache.store("app", "universal", make(tmp_path, "nightly-a"), "")
    time.sleep(0.01)
    cache.store("app", "universal", make(tmp_path, "nightly-b"), "")
    assert [e.version for e in cache.entries("app")] == ["nightly-b", "nightly-a"]


def test_index_rebuilt_when_corrupt(cache, tmp_path):
    cache.store("app", "arm64-v8a", make(tmp_path, "1.0"), "http://u")
    cache.store("app", "universal", make(tmp_path, "2.0"), "http://u")
    (cache.root / "app" / "index.json").write_text("{not json")
    assert [(e.version, e.abi) for e in cache.entries("app")] == [("2.0", "universal"), ("1.0", "arm64-v8a")]
    (cache.root / "app" / "index.json").unlink()
    assert len(cache.entries("app")) == 2
    assert (cache.root / "app" / "index.json").exists()


def test_entries_drop_missing_files(cache, tmp_path):
    e = cache.store("app", "universal", make(tmp_path, "1.0"), "")
    cache.store("app", "universal", make(tmp_path, "2.0"), "")
    e.path.unlink()
    assert [x.version for x in cache.entries("app")] == ["2.0"]


@pytest.mark.parametrize("version", ["../x", "a/b", "1 0", ".hidden", "../../etc/passwd", "a\\b"])
def test_safe_version_cannot_escape_root(cache, tmp_path, version):
    e = cache.store("app", "universal", make(tmp_path, version, name="in.apk"), "")
    assert e.path.parent == cache.root / "app"
    assert e.path.resolve().is_relative_to((cache.root / "app").resolve())
    assert not e.path.name.startswith(".")
    assert e.version == version
    assert cache.get("app", version, "universal").version == version
    assert not (tmp_path / "x__universal.apk").exists()


def test_verify_deletes_on_mismatch(cache, tmp_path):
    e = cache.store("app", "universal", make(tmp_path, "1.0"), "")
    assert cache.verify(e) is True
    e.path.write_text("tampered")
    assert cache.verify(e) is False
    assert not e.path.exists()
    assert cache.entries("app") == []


def test_prune_keeps_3_and_protected(cache, tmp_path):
    for i in range(1, 6):
        cache.store("app", "universal", make(tmp_path, f"{i}.0"), "")
        time.sleep(0.01)
    deleted = cache.prune("app", 3, {"1.0"})
    assert sorted(e.version for e in deleted) == ["2.0"]
    assert sorted(e.version for e in cache.entries("app")) == ["1.0", "3.0", "4.0", "5.0"]
    assert not deleted[0].path.exists()


def test_prune_removes_orphan_files(cache, tmp_path):
    cache.store("app", "universal", make(tmp_path, "1.0"), "")
    orphan = cache.root / "app" / "9.9__universal.apk"
    orphan.write_text("org.x|9.9")
    cache.prune("app", 3, set())
    assert not orphan.exists()
    assert [e.version for e in cache.entries("app")] == ["1.0"]


def test_migrate_v1_moves_and_is_idempotent(cache, tmp_path):
    root = cache.root
    root.mkdir(parents=True)
    (root / ("a" * 64 + ".apk")).write_text("org.x|1.5")
    (root / ("b" * 64 + ".apk")).write_text("org.unknown|1.0")
    (root / ("c" * 64 + ".apk")).write_text("garbage")
    cache.store("other", "universal", make(tmp_path, "3.0", "org.o"), "")
    moved = cache.migrate_v1(tmp_path / "cache", lambda p: "app" if p == "org.x" else None)
    assert moved == 1
    assert sorted(p.name for p in root.glob("*.apk")) == []
    e = cache.get("app", "1.5", "universal")
    assert e is not None and e.source_url == "" and e.path.exists()
    assert cache.get("other", "3.0", "universal") is not None
    assert cache.migrate_v1(tmp_path / "cache", lambda p: "app") == 0
    assert len(cache.entries("app")) == 1


def test_concurrent_store_keeps_every_entry(cache, tmp_path):
    # parallel apply runs store APKs of the same app at once: no index row may be lost
    n_threads, per_thread = 16, 8
    barrier = threading.Barrier(n_threads)

    def store(t: int) -> None:
        srcs = [make(tmp_path, f"{t}.{i}") for i in range(per_thread)]
        barrier.wait()
        for src in srcs:
            cache.store("app", "universal", src, f"http://u/{src.name}")

    threads = [threading.Thread(target=store, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = n_threads * per_thread
    assert len(cache.entries("app")) == total
    assert cache.prune("app", total, set()) == []
    assert len(list((cache.root / "app").glob("*.apk"))) == total


def test_verify_keeps_a_file_stored_again_meanwhile(cache, tmp_path):
    import dataclasses

    e = cache.store("app", "universal", make(tmp_path, "1.0"), "")
    # an entry read before a concurrent re-store of the same version/abi: its checksum is no longer the indexed one
    stale = dataclasses.replace(e, sha256="0" * 64)
    assert cache.verify(stale) is False
    assert e.path.exists()
    assert cache.get("app", "1.0", "universal") == e
