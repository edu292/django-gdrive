import pytest
from conftest import make_api_file
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import storages

from django_gdrive.tasks import delete_file, sync_file_to_drive


def test_sync_file_to_drive_uploads_local_file(
    drive_settings, mock_drive_service
) -> None:
    local = storages["local"]
    local.save("sync/item.txt", ContentFile(b"payload"))

    files_api = mock_drive_service.files()
    files_api.list().execute.side_effect = [{"files": []}, {"files": []}]
    files_api.create().execute.side_effect = [
        {"id": "folder_sync"},
        make_api_file(
            file_id="drive_item_77",
            name="item.txt",
            path="sync/item.txt",
            size=7,
            parent_id="folder_sync",
        ),
    ]

    result = sync_file_to_drive.func("cached_gdrive", "sync/item.txt")
    assert result == "drive_item_77"


def test_sync_file_to_drive_returns_none_if_local_missing(
    drive_settings, mock_drive_service
) -> None:
    assert sync_file_to_drive.func("cached_gdrive", "missing.txt") is None


def test_sync_file_to_drive_rejects_unsupported_storage(
    drive_settings, mock_drive_service
) -> None:
    with pytest.raises(ImproperlyConfigured, match="push_local_to_drive"):
        sync_file_to_drive.func("gdrive", "any.txt")


def test_delete_file_uses_delete_remote_for_cached_storage(
    drive_settings, mock_drive_service
) -> None:
    local = storages["local"]
    local.save("keep_local.txt", ContentFile(b"data"))

    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {
        "files": [
            make_api_file(
                file_id="remote_1",
                name="keep_local.txt",
                path="keep_local.txt",
                size=4,
                parent_id="root_drive_id",
            )
        ]
    }

    delete_file.func("cached_gdrive", "keep_local.txt")

    files_api.update().execute.assert_called_once()
    assert local.exists("keep_local.txt") is True


def test_delete_file_falls_back_to_delete_for_direct_storage(
    drive_settings, mock_drive_service
) -> None:
    files_api = mock_drive_service.files()
    files_api.list().execute.return_value = {"files": []}

    delete_file.func("gdrive", "nonexistent.txt")
    files_api.update().execute.assert_not_called()
