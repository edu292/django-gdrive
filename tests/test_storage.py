import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
from conftest import make_api_file, make_spool
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile, File
from django.core.files.storage import storages
from django.tasks import default_task_backend
from django.test import override_settings

from django_gdrive.client import DriveItem, hash_path
from django_gdrive.storage import GoogleDriveStorage

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _reset_task_backend(drive_settings):
    default_task_backend.clear()
    yield
    default_task_backend.clear()


def test_storage_configuration_errors(drive_settings) -> None:
    unregistered = GoogleDriveStorage()
    with pytest.raises(ImproperlyConfigured, match="settings.STORAGES"):
        _ = unregistered.storage_alias

    with (
        override_settings(
            STORAGES={
                "cached_gdrive": {
                    "BACKEND": "django_gdrive.storage.CachedGoogleDriveStorage",
                    "OPTIONS": {"local_storage": "cached_gdrive"},
                }
            }
        ),
        pytest.raises(ImproperlyConfigured, match="cannot point to"),
    ):
        _ = storages["cached_gdrive"].local_storage


def test_direct_storage_save_open_and_delete(mock_drive_service, tmp_path) -> None:
    storage = storages["gdrive"]
    files_api = mock_drive_service.files()

    created_payload = make_api_file(
        file_id="file_1",
        name="note.txt",
        path="notes/note.txt",
        size=4,
        parent_id="folder_1",
    )
    files_api.list().execute.side_effect = [
        {"files": []},
        {"files": []},
        {"files": []},
        {"files": []},
    ]
    files_api.create().execute.side_effect = [
        {"id": "folder_1"},
        created_payload,
    ]

    src_file = tmp_path / "note.txt"
    src_file.write_bytes(b"ping")
    content = File(src_file.open("rb"))
    content.close()
    assert content.closed is True

    saved = storage.save("notes/note.txt", content)
    assert saved == "notes/note.txt"
    assert content.closed is True
    assert storage.exists("notes/note.txt") is True
    assert storage.size("notes/note.txt") == 4
    assert (
        storage.url("notes/note.txt") == "https://drive.google.com/file/d/file_1/view"
    )

    storage.client.cache.set_item(
        hash_path("notes/note.txt"),
        DriveItem("file_1", "note.txt", "text/plain", 0, "folder_1"),
    )
    with storage.open("notes/note.txt", "r") as f:
        assert f.read() == ""

    storage.delete("notes/note.txt")
    assert storage.exists("notes/note.txt") is False


def test_cached_storage_saves_locally_and_enqueues_sync(
    mock_drive_service, monkeypatch
) -> None:
    storage = storages["cached_gdrive"]
    local = storages["local"]

    mock_drive_service.files().list().execute.return_value = {"files": []}
    mock_task = MagicMock()
    monkeypatch.setattr("django_gdrive.storage.sync_file_to_drive", mock_task)

    saved = storage.save("docs/a.txt", ContentFile(b"local-first"))

    assert saved == "docs/a.txt"
    assert local.exists("docs/a.txt") is True
    mock_drive_service.files().create().execute.assert_not_called()
    mock_task.enqueue.assert_called_once_with("cached_gdrive", "docs/a.txt")


def test_cached_storage_fallback_size_and_url_hydration(stub_remote_file) -> None:
    storage = storages["cached_gdrive"]
    local = storages["local"]
    stub_remote_file("reports/report.txt", content=b"from-remote")

    # Before local hydration, size() reads from remote metadata without downloading
    assert storage.size("reports/report.txt") == 11
    assert local.exists("reports/report.txt") is False

    # url() triggers _ensure_local() and hydrates local storage
    assert storage.url("reports/report.txt") == local.url("reports/report.txt")
    assert local.exists("reports/report.txt") is True


def test_cached_storage_delete_removes_local_and_enqueues_remote_delete(
    monkeypatch,
) -> None:
    storage = storages["cached_gdrive"]
    local = storages["local"]
    local.save("docs/gone.txt", ContentFile(b"bye"))

    mock_task = MagicMock()
    monkeypatch.setattr("django_gdrive.storage.delete_file", mock_task)

    storage.delete("docs/gone.txt")

    assert local.exists("docs/gone.txt") is False
    mock_task.enqueue.assert_called_once_with("cached_gdrive", "docs/gone.txt")


def test_cached_storage_concurrent_write_back_hydrates_once(monkeypatch) -> None:
    storage = storages["cached_gdrive"]
    local = storages["local"]
    barrier = threading.Barrier(2)

    remote_item = DriveItem("remote_55", "shared.txt", "text/plain", 7, "root_drive_id")
    monkeypatch.setattr(storage.client, "find_by_path", lambda path: remote_item)

    download_count = 0
    guard = threading.Lock()

    def _slow_download(item: DriveItem):
        nonlocal download_count
        time.sleep(0.03)
        with guard:
            download_count += 1
        return make_spool(b"payload")

    monkeypatch.setattr(storage.client, "download", _slow_download)

    def _reader() -> bytes:
        barrier.wait()
        with storage.open("shared.txt", "rb") as f:
            return f.read()

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(_reader)
        r2 = pool.submit(_reader)
        assert r1.result() == b"payload"
        assert r2.result() == b"payload"

    assert download_count == 1
    assert local.exists("shared.txt") is True


def test_cached_storage_write_back_cleans_temp_file_on_copy_failure(
    drive_settings, monkeypatch
) -> None:
    storage = storages["cached_gdrive"]
    local = storages["local"]

    remote_item = DriveItem(
        "remote_err", "broken.txt", "text/plain", 10, "root_drive_id"
    )
    monkeypatch.setattr(storage.client, "find_by_path", lambda path: remote_item)

    class BrokenSpool:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size: int = -1) -> bytes:
            raise OSError("disk read interrupted")

    monkeypatch.setattr(storage.client, "download", lambda item: BrokenSpool())

    with pytest.raises(OSError, match="disk read interrupted"):
        storage.open("sub/broken.txt", "rb")

    assert local.exists("sub/broken.txt") is False
    assert list((drive_settings / "sub").iterdir()) == []


def test_cached_storage_write_back_handles_none_permissions(
    stub_remote_file,
) -> None:
    storage = storages["cached_gdrive"]
    stub_remote_file("perm.txt", content=b"ok")

    with override_settings(FILE_UPLOAD_PERMISSIONS=None):
        storage.local_storage.file_permissions_mode = None
        with storage.open("perm.txt", "rb") as f:
            assert f.read() == b"ok"


def test_storage_validation_and_empty_name_guards() -> None:
    direct = storages["gdrive"]
    cached = storages["cached_gdrive"]

    with pytest.raises(ValueError, match="read modes"):
        direct.open("file.txt", "wb")
    with pytest.raises(ValueError, match="read modes"):
        cached.open("file.txt", "ab")
    with pytest.raises(ValueError, match="cannot be empty"):
        cached._save("", File(None))
    with pytest.raises(FileNotFoundError):
        direct.size("")
    with pytest.raises(FileNotFoundError):
        cached.size("")
    with pytest.raises(FileNotFoundError):
        direct.url("")

    assert direct.exists("") is False
    assert cached.exists("") is False
    cached.delete("")
