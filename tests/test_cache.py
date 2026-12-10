import pytest

from django_gdrive.client import (
    DEFAULT_FOLDER_TTL,
    DEFAULT_ITEM_TTL,
    DEFAULT_LOCK_TTL,
    DriveCache,
    DriveItem,
    LockableCacheBackend,
    _NullCache,
)


@pytest.fixture
def sample_item() -> DriveItem:
    return DriveItem(
        id="file_1",
        name="report.pdf",
        mime_type="application/pdf",
        size=128,
        parent_id="root",
        path_hash="hash_1",
    )


def test_null_cache_fallback(sample_item: DriveItem) -> None:
    cache = DriveCache(None, namespace="ns")
    assert isinstance(cache.backend, _NullCache)

    cache.set_item("h1", sample_item)
    assert cache.get_item("h1") is None
    assert cache.delete_item("h1") is None
    with cache.lock_path("h1"):
        pass


def test_ttl_sentinel_distinguishes_default_from_infinite(
    fake_cache, sample_item: DriveItem
) -> None:
    default_cache = DriveCache(fake_cache, namespace="ns")
    infinite_cache = DriveCache(
        fake_cache, namespace="ns", item_ttl=None, folder_ttl=None
    )

    default_cache.set_item("h1", sample_item)
    default_cache.set_folder("root", "docs", "folder_1")
    assert fake_cache.store["gdrive:ns:item:h1"][1] == DEFAULT_ITEM_TTL
    folder_key = next(k for k in fake_cache.store if ":folder:" in k)
    assert fake_cache.store[folder_key][1] == DEFAULT_FOLDER_TTL

    infinite_cache.set_item("h2", sample_item)
    infinite_cache.set_folder("root", "archive", "folder_2")
    assert fake_cache.store["gdrive:ns:item:h2"][1] is None
    archive_key = next(
        k for k in fake_cache.store if ":folder:" in k and k != folder_key
    )
    assert fake_cache.store[archive_key][1] is None


def test_invalidate_folder_chain_walks_and_stops_on_miss(fake_cache) -> None:
    cache = DriveCache(fake_cache, namespace="ns")
    cache.set_folder("root", "2026", "f_2026")
    cache.set_folder("f_2026", "12", "f_12")
    cache.set_folder("f_12", "invoices", "f_inv")

    cache.invalidate_folder_chain("root", ("2026", "12", "invoices"))

    assert cache.get_folder("root", "2026") is None
    assert cache.get_folder("f_2026", "12") is None
    assert cache.get_folder("f_12", "invoices") is None


def test_lock_uses_native_lockable_backend(lockable_cache) -> None:
    assert isinstance(lockable_cache, LockableCacheBackend)
    cache = DriveCache(lockable_cache, namespace="ns")

    with cache.lock_path("abc", blocking_timeout=5.0):
        pass

    assert lockable_cache.acquired_locks == [
        ("gdrive:ns:lock:path:abc", DEFAULT_LOCK_TTL, 5.0)
    ]


def test_lock_spin_fallback_acquires_and_releases(fake_cache) -> None:
    cache = DriveCache(fake_cache, namespace="ns")

    with cache.lock_path("abc"):
        assert "gdrive:ns:lock:path:abc" in fake_cache.store

    assert "gdrive:ns:lock:path:abc" not in fake_cache.store


def test_lock_spin_fallback_does_not_clobber_stolen_lock(fake_cache) -> None:
    cache = DriveCache(fake_cache, namespace="ns")

    with cache.lock_path("abc"):
        # Simulate TTL expiry and another worker acquiring the lock
        fake_cache.store["gdrive:ns:lock:path:abc"] = ("other-worker-token", 30)

    assert fake_cache.get("gdrive:ns:lock:path:abc") == "other-worker-token"


def test_lock_spin_fallback_times_out_when_held(fake_cache) -> None:
    cache = DriveCache(fake_cache, namespace="ns")
    fake_cache.add("gdrive:ns:lock:path:abc", "other-worker", timeout=30)

    with pytest.raises(TimeoutError), cache.lock_path("abc", blocking_timeout=0.06):
        pass
