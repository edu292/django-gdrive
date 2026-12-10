import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
from conftest import http_error, make_api_file
from googleapiclient.errors import HttpError

from django_gdrive.client import (
    CHUNK_SIZE,
    FOLDER_MIME_TYPE,
    SPOOL_THRESHOLD,
    DriveClient,
    DriveItem,
    DriveScope,
    escape_query,
    hash_path,
    open_binary_stream,
)


def test_drive_scope_and_item_properties() -> None:
    assert DriveScope.resolve(None) is DriveScope.FULL
    assert DriveScope.resolve(DriveScope.FILE) is DriveScope.FILE
    assert DriveScope.resolve("READONLY") is DriveScope.READONLY
    assert DriveScope.READONLY.url.endswith("/drive.readonly")

    with pytest.raises(ValueError):
        DriveScope.resolve("invalid")

    folder = DriveItem("f1", "docs", FOLDER_MIME_TYPE, 0, None)
    assert folder.is_folder is True
    assert folder.web_view_link == "https://drive.google.com/drive/folders/f1"


def test_find_by_path_caches_hit(drive_client, mock_drive_service) -> None:
    mock_drive_service.files().list().execute.return_value = {
        "files": [make_api_file()]
    }

    first = drive_client.find_by_path("docs/hello.txt")
    second = drive_client.find_by_path("docs/hello.txt")

    assert first is not None
    assert first == second
    assert mock_drive_service.files().list().execute.call_count == 1


def test_upload_creates_folders_and_file_on_miss(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.side_effect = [{"files": []}, {"files": []}]
    files_api.create().execute.side_effect = [
        {"id": "folder_docs"},
        make_api_file(),
    ]

    item = drive_client.upload("docs/hello.txt", io.BytesIO(b"hello"))

    assert item.id == "file_123"
    assert drive_client.find_by_path("docs/hello.txt") == item
    assert files_api.list().execute.call_count == 2


def test_upload_skips_active_check_on_live_fetch_and_updates(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {"files": [make_api_file(size=5)]}
    files_api.update().execute.return_value = make_api_file(size=11)

    item = drive_client.upload("docs/hello.txt", io.BytesIO(b"hello world"))

    assert item.size == 11
    files_api.get().execute.assert_not_called()


def test_upload_recovers_from_stale_cached_item(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {
        "files": [make_api_file(file_id="stale_id")]
    }
    drive_client.find_by_path("docs/hello.txt")

    files_api.get().execute.return_value = {"id": "stale_id", "trashed": True}
    files_api.list().execute.return_value = {"files": [{"id": "folder_docs"}]}
    files_api.create().execute.return_value = make_api_file(file_id="fresh_id")

    item = drive_client.upload("docs/hello.txt", io.BytesIO(b"hello"))

    assert item.id == "fresh_id"
    files_api.update().execute.assert_not_called()


def test_upload_recovers_when_update_returns_404(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.side_effect = [
        {"files": [make_api_file(file_id="vanished_id")]},
        {"files": [{"id": "folder_docs"}]},
    ]
    files_api.update().execute.side_effect = http_error(404)
    files_api.create().execute.return_value = make_api_file(file_id="recreated_id")

    item = drive_client.upload("docs/hello.txt", io.BytesIO(b"hello"))

    assert item.id == "recreated_id"


def test_upload_propagates_non_404_update_error(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {"files": [make_api_file()]}
    files_api.update().execute.side_effect = http_error(500)

    with pytest.raises(HttpError):
        drive_client.upload("docs/hello.txt", io.BytesIO(b"hello"))


def test_upload_recovers_from_stale_cached_folder_on_404(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    drive_client.cache.set_folder("root_id", "docs", "deleted_folder_id")
    files_api.list().execute.side_effect = [
        {"files": []},
        {"files": []},
    ]
    files_api.create().execute.side_effect = [
        http_error(404),
        {"id": "new_folder_id"},
        make_api_file(file_id="created_id"),
    ]

    item = drive_client.upload("docs/hello.txt", io.BytesIO(b"hello"))

    assert item.id == "created_id"
    assert drive_client.cache.get_folder("root_id", "docs") == "new_folder_id"


def test_trash_by_path_propagates_non_404_errors(
    drive_client, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {"files": [make_api_file()]}
    files_api.update().execute.side_effect = http_error(403)

    with pytest.raises(HttpError):
        drive_client.trash_by_path("docs/hello.txt")

    assert drive_client.cache.get_item(hash_path("docs/hello.txt")) is not None


def test_concurrent_folder_creation_creates_folder_once(
    monkeypatch, lockable_cache
) -> None:
    create_calls = 0
    create_guard = threading.Lock()

    class ThreadSafeFilesAPI:
        def list(self, **kwargs):
            req = MagicMock()
            req.execute.return_value = {"files": []}
            return req

        def create(self, **kwargs):
            nonlocal create_calls
            body = kwargs.get("body", {})
            req = MagicMock()
            if body.get("mimeType") == FOLDER_MIME_TYPE:
                time.sleep(0.03)
                with create_guard:
                    create_calls += 1
                req.execute.return_value = {"id": "shared_folder_id"}
            else:
                req.execute.return_value = make_api_file(name=body["name"])
            return req

    files_api = ThreadSafeFilesAPI()
    service = type("StubService", (), {"files": staticmethod(lambda: files_api)})()
    monkeypatch.setattr(
        "django_gdrive.client.service_account.Credentials.from_service_account_file",
        lambda *a, **kw: object(),
    )
    monkeypatch.setattr("django_gdrive.client.build", lambda *a, **kw: service)

    client = DriveClient("creds.json", "root_id", cache=lockable_cache)
    barrier = threading.Barrier(2, timeout=5)

    def _worker(filename: str) -> DriveItem:
        barrier.wait()
        return client.upload(f"invoices/{filename}", io.BytesIO(b"pdf"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, "a.pdf")
        f2 = pool.submit(_worker, "b.pdf")
        assert f1.result().name == "a.pdf"
        assert f2.result().name == "b.pdf"

    assert create_calls == 1


def test_thread_local_service_creates_one_client_per_thread(
    monkeypatch, fake_cache
) -> None:
    build_calls: list[int] = []
    monkeypatch.setattr(
        "django_gdrive.client.service_account.Credentials.from_service_account_file",
        MagicMock(return_value=MagicMock()),
    )
    monkeypatch.setattr(
        "django_gdrive.client.build",
        lambda *a, **kw: build_calls.append(threading.get_ident()) or MagicMock(),
    )

    client = DriveClient("creds.json", "root_id", cache=fake_cache)
    barrier = threading.Barrier(2, timeout=5)

    def _access_service() -> int:
        barrier.wait()
        _ = client.service
        _ = client.service
        return threading.get_ident()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_access_service)
        f2 = pool.submit(_access_service)
        t1 = f1.result()
        t2 = f2.result()

    assert t1 != t2
    assert len(build_calls) == 2


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([b"hello ", b"world"], b"hello world"),
        (["text ", "chunks"], b"text chunks"),
    ],
)
def test_open_binary_stream_spools_non_seekable_streams(
    chunks: list[bytes | str], expected: bytes
) -> None:
    class NonSeekableStream:
        def __init__(self, items: list[bytes | str]) -> None:
            self._items = iter(items)

        def read(self, size: int = -1) -> bytes | str:
            return next(self._items, b"")

        def seek(self, *args) -> int:
            raise io.UnsupportedOperation("cannot seek")

    with open_binary_stream(NonSeekableStream(chunks)) as (bin_stream, size):  # type: ignore[arg-type]
        assert size == len(expected)
        assert bin_stream.read() == expected


def test_upload_uses_resumable_for_large_files(
    drive_client, mock_drive_service, monkeypatch
) -> None:
    captured_media = {}

    class FakeMediaUpload:
        def __init__(self, fd, mimetype, chunksize, resumable) -> None:
            captured_media["chunksize"] = chunksize
            captured_media["resumable"] = resumable

    monkeypatch.setattr("django_gdrive.client.MediaIoBaseUpload", FakeMediaUpload)

    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {"files": []}
    files_api.create().execute.return_value = make_api_file(path="big.bin")

    drive_client.upload("big.bin", io.BytesIO(b"x"), size=SPOOL_THRESHOLD + 1)

    assert captured_media == {"chunksize": CHUNK_SIZE, "resumable": True}


def test_download_multi_chunk_and_404_eviction(
    drive_client, mock_drive_service, monkeypatch
) -> None:
    class MultiChunkDownloader:
        def __init__(self, fd, request, chunksize) -> None:
            self._fd = fd
            self._step = 0

        def next_chunk(self, num_retries: int = 3):
            self._step += 1
            if self._step == 1:
                self._fd.write(b"part1-")
                return None, False
            self._fd.write(b"part2")
            return None, True

    monkeypatch.setattr(
        "django_gdrive.client.MediaIoBaseDownload", MultiChunkDownloader
    )

    path_hash = hash_path("docs/multi.txt")
    item = DriveItem("id_1", "multi.txt", "text/plain", 11, "root_id", path_hash)
    drive_client.cache.set_item(path_hash, item)

    with drive_client.download(item) as spool:
        assert spool.read() == b"part1-part2"

    class FailingDownloader:
        def __init__(self, fd, request, chunksize) -> None:
            pass

        def next_chunk(self, num_retries: int = 3):
            raise http_error(404)

    monkeypatch.setattr("django_gdrive.client.MediaIoBaseDownload", FailingDownloader)

    with pytest.raises(FileNotFoundError):
        drive_client.download(item)

    assert drive_client.cache.get_item(path_hash) is None


def test_path_normalization_and_query_escaping() -> None:
    assert hash_path("/docs\\sub/O'Reilly.txt") == hash_path("docs/sub/O'Reilly.txt")
    assert escape_query(r"O'Reilly\2026") == r"O\'Reilly\\2026"
