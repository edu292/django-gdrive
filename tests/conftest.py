import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any
from unittest.mock import MagicMock

import django
import pytest
from django.conf import settings
from django.core.files.storage import storages
from django.test.utils import override_settings
from googleapiclient.errors import HttpError

from django_gdrive.client import DriveClient, DriveItem, hash_path


def pytest_configure() -> None:
    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret-key",
            INSTALLED_APPS=[
                "django.contrib.admin",
                "django.contrib.auth",
                "django.contrib.contenttypes",
                "django.contrib.sessions",
                "django.contrib.messages",
            ],
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": ":memory:",
                }
            },
            TASKS={
                "default": {
                    "BACKEND": "django.tasks.backends.immediate.ImmediateBackend",
                }
            },
        )
        django.setup()


def http_error(status: int) -> HttpError:
    return HttpError(resp=MagicMock(status=status), content=b"{}")


def make_api_file(
    file_id: str = "file_123",
    name: str = "hello.txt",
    path: str = "docs/hello.txt",
    size: int = 5,
    mime_type: str = "text/plain",
    parent_id: str = "folder_docs",
    trashed: bool = False,
) -> dict[str, Any]:
    return {
        "id": file_id,
        "name": name,
        "mimeType": mime_type,
        "size": str(size),
        "parents": [parent_id],
        "trashed": trashed,
        "appProperties": {"path_hash": hash_path(path)},
    }


def make_spool(data: bytes) -> SpooledTemporaryFile[bytes]:
    spool = SpooledTemporaryFile(max_size=1024, mode="w+b")
    spool.write(data)
    spool.seek(0)
    return spool


@dataclass
class FakeCache:
    store: dict[str, tuple[Any, float | None]] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        entry = self.store.get(key)
        return default if entry is None else entry[0]

    def set(self, key: str, value: Any, timeout: float | None = None) -> None:
        self.store[key] = (value, timeout)

    def delete(self, key: str) -> bool:
        return self.store.pop(key, None) is not None

    def add(self, key: str, value: Any, timeout: float | None = None) -> bool:
        if key in self.store:
            return False
        self.store[key] = (value, timeout)
        return True


@dataclass
class FakeLockableCache(FakeCache):
    acquired_locks: list[tuple[str, float | None, float | None]] = field(
        default_factory=list
    )
    _guard: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _key_locks: dict[str, threading.Lock] = field(default_factory=dict, repr=False)

    @contextmanager
    def lock(
        self,
        key: str,
        timeout: float | None = None,
        blocking_timeout: float | None = None,
    ) -> Iterator[None]:
        with self._guard:
            key_lock = self._key_locks.setdefault(key, threading.Lock())
            self.acquired_locks.append((key, timeout, blocking_timeout))

        acquired = (
            key_lock.acquire(timeout=blocking_timeout)
            if blocking_timeout is not None
            else key_lock.acquire()
        )
        if not acquired:
            raise TimeoutError(f"Timed out waiting for lock {key}")
        try:
            yield
        finally:
            key_lock.release()


@pytest.fixture
def fake_cache() -> FakeCache:
    return FakeCache()


@pytest.fixture
def lockable_cache() -> FakeLockableCache:
    return FakeLockableCache()


@pytest.fixture
def mock_drive_service(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    service = MagicMock(name="drive_service")
    monkeypatch.setattr(
        "django_gdrive.client.service_account.Credentials.from_service_account_file",
        MagicMock(return_value=MagicMock()),
    )
    monkeypatch.setattr("django_gdrive.client.build", MagicMock(return_value=service))
    return service


@pytest.fixture
def drive_client(mock_drive_service: MagicMock, fake_cache: FakeCache) -> DriveClient:
    return DriveClient("creds.json", "root_id", cache=fake_cache)


@pytest.fixture
def drive_settings(tmp_path: Path) -> Iterator[Path]:
    media_root = tmp_path / "media"
    media_root.mkdir()
    creds_file = tmp_path / "creds.json"
    creds_file.write_text("{}")

    with override_settings(
        GDRIVE_CREDENTIALS_FILE=str(creds_file),
        GDRIVE_ROOT_FOLDER_ID="root_drive_id",
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": f"test-{tmp_path.name}",
            }
        },
        STORAGES={
            "local": {
                "BACKEND": "django.core.files.storage.FileSystemStorage",
                "OPTIONS": {"location": str(media_root)},
            },
            "gdrive": {
                "BACKEND": "django_gdrive.storage.GoogleDriveStorage",
            },
            "cached_gdrive": {
                "BACKEND": "django_gdrive.storage.CachedGoogleDriveStorage",
                "OPTIONS": {"local_storage": "local"},
            },
        },
        TASKS={
            "default": {
                "BACKEND": "django.tasks.backends.dummy.DummyBackend",
            }
        },
    ):
        yield media_root


@pytest.fixture
def stub_remote_file(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[str, bytes, str], DriveItem]:
    def _stub(
        path: str,
        content: bytes = b"remote-data",
        file_id: str = "remote_1",
    ) -> DriveItem:
        storage = storages["cached_gdrive"]
        item = DriveItem(
            id=file_id,
            name=path.rsplit("/", 1)[-1],
            mime_type="text/plain",
            size=len(content),
            parent_id="root_drive_id",
            path_hash=hash_path(path),
        )
        monkeypatch.setattr(
            storage.client,
            "find_by_path",
            lambda p: item if p == path else None,
        )
        monkeypatch.setattr(
            storage.client,
            "download",
            lambda _item: make_spool(content),
        )
        return item

    return _stub
