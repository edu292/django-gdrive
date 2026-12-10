# storage.py
import os
import tempfile
from functools import cached_property
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile, File
from django.core.files.storage import Storage, storages
from django.db import transaction
from django.utils.deconstruct import deconstructible

from .client import DriveClient, DriveItem, DriveScope
from .tasks import delete_file, sync_file_to_drive


@deconstructible
class BaseGoogleDriveStorage(Storage):
    def __init__(
        self,
        credentials_file: str | None = None,
        root_folder_id: str | None = None,
        scope: DriveScope | str | None = None,
    ) -> None:
        self.client = DriveClient(
            credentials_file=credentials_file or settings.GDRIVE_CREDENTIALS_FILE,
            root_folder_id=root_folder_id or settings.GDRIVE_ROOT_FOLDER_ID,
            scope=scope or getattr(settings, "GDRIVE_SCOPE", None),
        )

    @cached_property
    def storage_alias(self) -> str:
        for alias in settings.STORAGES:
            if storages[alias] is self:
                return alias
        raise ImproperlyConfigured("Register this backend in settings.STORAGES.")

    def delete(self, name: str) -> None:
        if not name:
            return
        transaction.on_commit(lambda: delete_file.enqueue(self.storage_alias, name))

    def _delete(self, name: str) -> None:
        self.client.trash_by_path(name)


@deconstructible
class GoogleDriveStorage(BaseGoogleDriveStorage):
    def _save(self, name: str, content: File) -> str:
        normalized = str(self.client.normalize_path(name))
        self.client.upload(normalized, content)
        return normalized

    def _open(self, name: str, mode: str = "rb") -> File:
        if any(flag in mode for flag in ("w", "a", "+")):
            raise ValueError("GoogleDriveStorage only supports read modes via open().")
        item = self.client.find_by_path(name)
        if not item:
            raise FileNotFoundError(f"File not found on Google Drive for path: {name}")
        raw = self.client.download(item)
        return ContentFile(raw if "b" in mode else raw.decode("utf-8"), name=name)

    def exists(self, name: str) -> bool:
        if not name:
            return False
        return self.client.find_by_path(name) is not None

    def size(self, name: str) -> int:
        item = self.client.find_by_path(name)
        if not item:
            raise FileNotFoundError(f"File not found on Google Drive for path: {name}")
        return item.size

    def url(self, name: str) -> str:
        item = self.client.find_by_path(name)
        if not item:
            raise FileNotFoundError(f"File not found for URL resolution: {name}")
        return item.web_view_link


@deconstructible
class CachedGoogleDriveStorage(BaseGoogleDriveStorage):
    def __init__(
        self,
        *,
        local_storage: str = "default",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.local_storage_alias = local_storage

    @cached_property
    def local_storage(self) -> Storage:
        resolved = storages[self.local_storage_alias]
        if resolved is self:
            raise ImproperlyConfigured(
                "local_storage alias cannot point to CachedGoogleDriveStorage itself."
            )
        return resolved

    def _save(self, name: str, content: File) -> str:
        saved_name = self.local_storage.save(name, content)
        transaction.on_commit(
            lambda: sync_file_to_drive.enqueue(self.storage_alias, saved_name)
        )
        return saved_name

    def push_local_to_drive(self, name: str) -> DriveItem:
        with self.local_storage.open(name, "rb") as fh:
            return self.client.upload(name, fh)

    def _write_back_local(self, name: str, raw: bytes) -> bool:
        try:
            full_path = self.local_storage.path(name)
        except NotImplementedError:
            if not self.local_storage.exists(name):
                self.local_storage.save(name, ContentFile(raw))
            return True

        parent = os.path.dirname(full_path)
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_gdrive_")
        try:
            with os.fdopen(fd, "wb") as tmp_file:
                tmp_file.write(raw)
            os.replace(tmp_path, full_path)
            return True
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def _open(self, name: str, mode: str = "rb") -> File:
        if any(flag in mode for flag in ("w", "a", "+")):
            raise ValueError(
                "CachedGoogleDriveStorage only supports read modes via open()."
            )
        if self.local_storage.exists(name):
            return self.local_storage.open(name, mode)

        item = self.client.find_by_path(name)
        if not item:
            raise FileNotFoundError(f"File not found on Google Drive for path: {name}")

        raw = self.client.download(item)
        if self._write_back_local(name, raw):
            return self.local_storage.open(name, mode)

        return ContentFile(raw if "b" in mode else raw.decode("utf-8"), name=name)

    def exists(self, name: str) -> bool:
        if not name:
            return False
        return (
            self.local_storage.exists(name)
            or self.client.find_by_path(name) is not None
        )

    def size(self, name: str) -> int:
        if self.local_storage.exists(name):
            return self.local_storage.size(name)
        item = self.client.find_by_path(name)
        if not item:
            raise FileNotFoundError(f"File not found on Google Drive for path: {name}")
        return item.size

    def delete(self, name: str) -> None:
        if not name:
            return
        if self.local_storage.exists(name):
            self.local_storage.delete(name)
        super().delete(name)

    def url(self, name: str) -> str:
        if self.local_storage.exists(name):
            return self.local_storage.url(name)
        item = self.client.find_by_path(name)
        if item:
            return item.web_view_link
        raise FileNotFoundError(f"File not found for URL resolution: {name}")
