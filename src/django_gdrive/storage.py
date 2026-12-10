import io
import os
import shutil
import tempfile
from contextlib import suppress
from functools import cached_property
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO

from django.conf import settings
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import File
from django.core.files.storage import Storage, storages
from django.db import transaction
from django.utils.deconstruct import deconstructible

from .client import UNSET, CacheBackend, DriveClient, DriveItem, DriveScope
from .tasks import delete_file, sync_file_to_drive


def _wrap_spool(spool: SpooledTemporaryFile[bytes], name: str, mode: str) -> File:
    if "b" in mode:
        return File(spool, name=name)
    return File(io.TextIOWrapper(spool, encoding="utf-8"), name=name)


@deconstructible
class GoogleDriveStorage(Storage):
    def __init__(
        self,
        credentials_file: str | None = None,
        root_folder_id: str | None = None,
        scope: DriveScope | str | None = None,
        cache: CacheBackend | str | None = "default",
        item_ttl: int | None | UNSET = UNSET,
        folder_ttl: int | None | UNSET = UNSET,
    ) -> None:
        resolved_cache: CacheBackend | None = (
            caches[cache] if isinstance(cache, str) else cache
        )

        self.client = DriveClient(
            credentials_file=credentials_file or settings.GDRIVE_CREDENTIALS_FILE,
            root_folder_id=root_folder_id or settings.GDRIVE_ROOT_FOLDER_ID,
            scope=scope or getattr(settings, "GDRIVE_SCOPE", None),
            cache=resolved_cache,
            item_ttl=item_ttl,
            folder_ttl=folder_ttl,
        )

    @cached_property
    def storage_alias(self) -> str:
        for alias in settings.STORAGES:
            if storages[alias] is self:
                return alias
        raise ImproperlyConfigured("Register this backend in settings.STORAGES.")

    def _get_item(self, name: str) -> DriveItem:
        if not name:
            raise FileNotFoundError("File name cannot be empty.")
        item = self.client.find_by_path(name)
        if not item:
            raise FileNotFoundError(f"File not found on Google Drive for path: {name}")
        return item

    def _save(self, name: str, content: File) -> str:
        size: int | None = None
        with suppress(AttributeError, OSError, ValueError):
            size = content.size

        was_closed = content.closed or content.file is None
        if was_closed:
            content.open("rb")

        try:
            stream: BinaryIO = content.file if content.file is not None else content  # type: ignore[assignment]
            self.client.upload(name, stream, size=size)
        finally:
            if was_closed:
                content.close()

        return name

    def _open(self, name: str, mode: str = "rb") -> File:
        if any(flag in mode for flag in ("w", "a", "+")):
            raise ValueError(
                f"{self.__class__.__name__} only supports read modes via open()."
            )

        item = self._get_item(name)
        spool = self.client.download(item)
        return _wrap_spool(spool, name=name, mode=mode)

    def delete(self, name: str) -> None:
        if name:
            self.client.trash_by_path(name)

    def exists(self, name: str) -> bool:
        if not name:
            return False
        return self.client.find_by_path(name) is not None

    def size(self, name: str) -> int:
        return self._get_item(name).size

    def url(self, name: str) -> str:
        return self._get_item(name).web_view_link


@deconstructible
class CachedGoogleDriveStorage(GoogleDriveStorage):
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
        if not name:
            raise ValueError("File name cannot be empty.")
        saved_name = self.local_storage.save(name, content)
        transaction.on_commit(
            lambda: sync_file_to_drive.enqueue(self.storage_alias, saved_name)
        )
        return saved_name

    def push_local_to_drive(self, name: str) -> DriveItem | None:
        try:
            with self.local_storage.open(name, "rb") as fh:
                size: int | None = None
                with suppress(AttributeError, OSError, ValueError):
                    size = fh.size
                stream: BinaryIO = fh.file if fh.file is not None else fh  # type: ignore[assignment]
                return self.client.upload(name, stream, size=size)
        except FileNotFoundError:
            return None

    def _write_back_local(self, name: str) -> None:
        with self.client.lock_path(name, timeout=60):
            if self.local_storage.exists(name):
                return

            item = self._get_item(name)
            full_path = self.local_storage.path(name)
            parent = os.path.dirname(full_path)
            os.makedirs(parent, exist_ok=True)

            with self.client.download(item) as spool:
                fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_gdrive_")
                try:
                    with os.fdopen(fd, "wb") as tmp_file:
                        shutil.copyfileobj(spool, tmp_file)
                    perms = getattr(
                        self.local_storage,
                        "file_permissions_mode",
                        settings.FILE_UPLOAD_PERMISSIONS,
                    )
                    if perms is not None:
                        os.chmod(tmp_path, perms)
                    os.replace(tmp_path, full_path)
                except BaseException:
                    with suppress(OSError):
                        os.unlink(tmp_path)
                    raise

    def _ensure_local(self, name: str) -> None:
        if not name:
            raise FileNotFoundError("File name cannot be empty.")
        if not self.local_storage.exists(name):
            self._write_back_local(name)

    def _open(self, name: str, mode: str = "rb") -> File:
        if any(flag in mode for flag in ("w", "a", "+")):
            raise ValueError(
                "CachedGoogleDriveStorage only supports read modes via open()."
            )
        self._ensure_local(name)
        return self.local_storage.open(name, mode)

    def exists(self, name: str) -> bool:
        if not name:
            return False
        return self.local_storage.exists(name) or super().exists(name)

    def size(self, name: str) -> int:
        if not name:
            raise FileNotFoundError("File name cannot be empty.")
        if self.local_storage.exists(name):
            return self.local_storage.size(name)
        return super().size(name)

    def url(self, name: str) -> str:
        self._ensure_local(name)
        return self.local_storage.url(name)

    def delete_local(self, name: str) -> None:
        if self.local_storage.exists(name):
            self.local_storage.delete(name)

    def delete_remote(self, name: str) -> None:
        super().delete(name)

    def delete(self, name: str) -> None:
        if not name:
            return
        self.delete_local(name)
        self.client.invalidate_path(name)
        transaction.on_commit(lambda: delete_file.enqueue(self.storage_alias, name))
