import io
import mimetypes
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, Protocol, runtime_checkable

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
ITEM_FIELDS = "id, name, mimeType, size, parents, trashed, appProperties"
PATH_HASH_KEY = "path_hash"

SPOOL_THRESHOLD = 5 * 1024 * 1024
CHUNK_SIZE = 4 * 1024 * 1024

DEFAULT_ITEM_TTL = 300
DEFAULT_FOLDER_TTL = 1800
DEFAULT_LOCK_TTL = 30

UNSET = sentinel("UNSET")


class CacheBackend(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any, timeout: float | None = ...) -> None: ...
    def delete(self, key: str) -> Any: ...
    def add(self, key: str, value: Any, timeout: float | None = ...) -> bool: ...


@runtime_checkable
class LockableCacheBackend(CacheBackend, Protocol):
    def lock(
        self,
        key: str,
        timeout: float | None = ...,
        blocking_timeout: float | None = ...,
    ) -> AbstractContextManager[Any]: ...


class _NullCache:
    def get(self, key: str, default: Any = None) -> Any:
        return default

    def set(self, key: str, value: Any, timeout: float | None = None) -> None:
        pass

    def delete(self, key: str) -> bool:
        return False

    def add(self, key: str, value: Any, timeout: float | None = None) -> bool:
        return True


class DriveCache:
    def __init__(
        self,
        backend: CacheBackend | None,
        namespace: str,
        item_ttl: int | None | UNSET = UNSET,
        folder_ttl: int | None | UNSET = UNSET,
        lock_ttl: int | None = None,
    ) -> None:
        self.backend: CacheBackend = backend if backend is not None else _NullCache()
        self.prefix = f"gdrive:{namespace}"
        self.item_ttl = DEFAULT_ITEM_TTL if item_ttl is UNSET else item_ttl
        self.folder_ttl = DEFAULT_FOLDER_TTL if folder_ttl is UNSET else folder_ttl
        self.lock_ttl = DEFAULT_LOCK_TTL if lock_ttl is None else lock_ttl

    def _key(self, category: str, identifier: str) -> str:
        return f"{self.prefix}:{category}:{identifier}"

    def _folder_identifier(self, parent_id: str, folder_name: str) -> str:
        name_hash = sha256(folder_name.encode("utf-8")).hexdigest()
        return f"{parent_id}:{name_hash}"

    def get_item(self, path_hash: str) -> DriveItem | None:
        return self.backend.get(self._key("item", path_hash))

    def set_item(self, path_hash: str, item: DriveItem) -> None:
        self.backend.set(self._key("item", path_hash), item, timeout=self.item_ttl)

    def delete_item(self, path_hash: str) -> None:
        self.backend.delete(self._key("item", path_hash))

    def get_folder(self, parent_id: str, folder_name: str) -> str | None:
        identifier = self._folder_identifier(parent_id, folder_name)
        return self.backend.get(self._key("folder", identifier))

    def set_folder(self, parent_id: str, folder_name: str, folder_id: str) -> None:
        identifier = self._folder_identifier(parent_id, folder_name)
        self.backend.set(
            self._key("folder", identifier),
            folder_id,
            timeout=self.folder_ttl,
        )

    def invalidate_folder_chain(self, root_id: str, parts: tuple[str, ...]) -> None:
        parent_id = root_id
        for folder_name in parts:
            key = self._key("folder", self._folder_identifier(parent_id, folder_name))
            next_id = self.backend.get(key)
            self.backend.delete(key)
            if not next_id:
                break
            parent_id = next_id

    def lock_folder(
        self,
        parent_id: str,
        folder_name: str,
        *,
        timeout: int | None = None,
        blocking_timeout: float = 15.0,
    ) -> AbstractContextManager[None]:
        identifier = self._folder_identifier(parent_id, folder_name)
        return self.lock(
            f"folder:{identifier}",
            timeout=timeout,
            blocking_timeout=blocking_timeout,
        )

    def lock_path(
        self,
        path_hash: str,
        *,
        timeout: int | None = None,
        blocking_timeout: float = 30.0,
    ) -> AbstractContextManager[None]:
        return self.lock(
            f"path:{path_hash}",
            timeout=timeout,
            blocking_timeout=blocking_timeout,
        )

    @contextmanager
    def lock(
        self,
        name: str,
        *,
        timeout: int | None = None,
        blocking_timeout: float = 15.0,
    ) -> Iterator[None]:
        lock_key = self._key("lock", name)
        effective_ttl = self.lock_ttl if timeout is None else timeout

        if isinstance(self.backend, LockableCacheBackend):
            with self.backend.lock(
                lock_key, timeout=effective_ttl, blocking_timeout=blocking_timeout
            ):
                yield
            return

        token = uuid.uuid4().hex
        deadline = time.monotonic() + blocking_timeout
        acquired = False

        while time.monotonic() < deadline:
            if self.backend.add(lock_key, token, timeout=effective_ttl):
                acquired = True
                break
            time.sleep(0.05)

        if not acquired:
            raise TimeoutError(f"Timed out acquiring Drive lock for {name}")

        try:
            yield
        finally:
            if self.backend.get(lock_key) == token:
                self.backend.delete(lock_key)


class DriveScope(StrEnum):
    FULL = "full"
    FILE = "file"
    READONLY = "readonly"

    @property
    def url(self) -> str:
        match self:
            case DriveScope.FULL:
                return "https://www.googleapis.com/auth/drive"
            case DriveScope.FILE:
                return "https://www.googleapis.com/auth/drive.file"
            case DriveScope.READONLY:
                return "https://www.googleapis.com/auth/drive.readonly"

    @classmethod
    def resolve(cls, scope: DriveScope | str | None) -> DriveScope:
        if scope is None:
            return cls.FULL
        if isinstance(scope, cls):
            return scope
        return cls(scope.lower())


@dataclass(frozen=True, slots=True)
class DriveItem:
    id: str
    name: str
    mime_type: str
    size: int
    parent_id: str | None
    path_hash: str | None = None
    trashed: bool = False

    @property
    def is_folder(self) -> bool:
        return self.mime_type == FOLDER_MIME_TYPE

    @property
    def web_view_link(self) -> str:
        if self.is_folder:
            return f"https://drive.google.com/drive/folders/{self.id}"
        return f"https://drive.google.com/file/d/{self.id}/view"

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> DriveItem:
        parents = data.get("parents") or []
        app_props = data.get("appProperties") or {}
        return cls(
            id=data["id"],
            name=data["name"],
            mime_type=data["mimeType"],
            size=int(data.get("size", 0)),
            parent_id=parents[0] if parents else None,
            path_hash=app_props.get(PATH_HASH_KEY),
            trashed=bool(data.get("trashed", False)),
        )


def normalize_path(path: str) -> PurePosixPath:
    cleaned = path.replace("\\", "/").lstrip("/")
    return PurePosixPath(cleaned)


def escape_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def hash_path(path: str) -> str:
    normalized = str(normalize_path(path))
    return sha256(normalized.encode("utf-8")).hexdigest()


def is_not_found(exc: HttpError) -> bool:
    return getattr(exc.resp, "status", None) in (404, 410)


@contextmanager
def open_binary_stream(
    stream: BinaryIO,
    size: int | None = None,
) -> Iterator[tuple[BinaryIO | SpooledTemporaryFile[bytes], int | None]]:
    spool: SpooledTemporaryFile[bytes] | None = None
    try:
        try:
            stream.seek(0)
            target: BinaryIO | SpooledTemporaryFile[bytes] = stream
        except AttributeError, io.UnsupportedOperation:
            spool = SpooledTemporaryFile(max_size=SPOOL_THRESHOLD, mode="w+b")  # noqa: SIM115
            while chunk := stream.read(64 * 1024):
                spool.write(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
            spool.seek(0)
            target = spool

        if size is None:
            with suppress(AttributeError, OSError, io.UnsupportedOperation):
                size = target.seek(0, io.SEEK_END)
                target.seek(0)

        yield target, size
    finally:
        if spool is not None:
            spool.close()


class DriveClient:
    def __init__(
        self,
        credentials_file: str,
        root_folder_id: str,
        *,
        scope: DriveScope | str | None = None,
        cache: CacheBackend | None = None,
        item_ttl: int | None | UNSET = UNSET,
        folder_ttl: int | None | UNSET = UNSET,
    ) -> None:
        self.credentials_file = credentials_file
        self.root_folder_id = root_folder_id
        self.scope = DriveScope.resolve(scope)
        self.cache = DriveCache(
            cache, namespace=root_folder_id, item_ttl=item_ttl, folder_ttl=folder_ttl
        )
        self._local = threading.local()

    @property
    def service(self) -> Any:
        if not hasattr(self._local, "service"):
            credentials = service_account.Credentials.from_service_account_file(
                self.credentials_file,
                scopes=(self.scope.url,),
            )
            self._local.service = build(
                "drive", "v3", credentials=credentials, cache_discovery=False
            )
        return self._local.service

    def _list_files(
        self,
        query: str,
        fields: str,
        page_size: int = 1,
    ) -> list[dict[str, Any]]:
        res = (
            self.service.files()
            .list(
                q=query,
                fields=f"files({fields})",
                pageSize=page_size,
                corpora="drive",
                driveId=self.root_folder_id,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        return res.get("files") or []

    def _is_active(self, file_id: str) -> bool:
        try:
            meta = (
                self.service.files()
                .get(fileId=file_id, fields="id, trashed", supportsAllDrives=True)
                .execute()
            )
            return not meta.get("trashed", False)
        except HttpError as exc:
            if is_not_found(exc):
                return False
            raise

    def _find_by_hash(self, path_hash: str) -> tuple[DriveItem | None, bool]:
        if cached := self.cache.get_item(path_hash):
            return cached, True

        query = (
            f"appProperties has {{ key='{PATH_HASH_KEY}' and value='{path_hash}' }} "
            "and trashed = false"
        )
        files = self._list_files(query, ITEM_FIELDS)
        if not files:
            self.cache.delete_item(path_hash)
            return None, False

        item = DriveItem.from_api(files[0])
        self.cache.set_item(path_hash, item)
        return item, False

    def find_by_path(self, path: str) -> DriveItem | None:
        item, _ = self._find_by_hash(hash_path(path))
        return item

    def invalidate_path(self, path: str) -> None:
        self.cache.delete_item(hash_path(path))

    def lock_path(
        self,
        path: str,
        *,
        timeout: int | None = None,
        blocking_timeout: float = 30.0,
    ) -> AbstractContextManager[None]:
        return self.cache.lock_path(
            hash_path(path),
            timeout=timeout,
            blocking_timeout=blocking_timeout,
        )

    def _ensure_folder_path(self, parts: tuple[str, ...]) -> str:
        parent_id = self.root_folder_id
        for folder_name in parts:
            if cached_id := self.cache.get_folder(parent_id, folder_name):
                parent_id = cached_id
                continue

            with self.cache.lock_folder(parent_id, folder_name):
                if cached_id := self.cache.get_folder(parent_id, folder_name):
                    parent_id = cached_id
                    continue

                escaped = escape_query(folder_name)
                query = (
                    f"name = '{escaped}' and mimeType = '{FOLDER_MIME_TYPE}' "
                    f"and '{escape_query(parent_id)}' in parents and trashed = false"
                )
                files = self._list_files(query, "id")
                if files:
                    folder_id = files[0]["id"]
                else:
                    created = (
                        self.service.files()
                        .create(
                            body={
                                "name": folder_name,
                                "mimeType": FOLDER_MIME_TYPE,
                                "parents": (parent_id,),
                            },
                            fields="id",
                            supportsAllDrives=True,
                        )
                        .execute()
                    )
                    folder_id = created["id"]

                self.cache.set_folder(parent_id, folder_name, folder_id)
                parent_id = folder_id

        return parent_id

    def _create_file(
        self,
        name: str,
        mime_type: str,
        parent_id: str,
        path_hash: str,
        media: MediaIoBaseUpload,
    ) -> dict[str, Any]:
        return (
            self.service.files()
            .create(
                body={
                    "name": name,
                    "mimeType": mime_type,
                    "parents": (parent_id,),
                    "appProperties": {PATH_HASH_KEY: path_hash},
                },
                fields=ITEM_FIELDS,
                supportsAllDrives=True,
                media_body=media,
            )
            .execute()
        )

    def upload(
        self,
        path: str,
        stream: BinaryIO,
        *,
        size: int | None = None,
    ) -> DriveItem:
        posix_path = normalize_path(path)
        path_hash = hash_path(path)
        mime_type = (
            mimetypes.guess_type(posix_path.name)[0] or "application/octet-stream"
        )

        with (
            open_binary_stream(stream, size=size) as (bin_stream, resolved_size),
            self.cache.lock_path(path_hash, timeout=60),
        ):
            resumable = resolved_size is None or resolved_size > SPOOL_THRESHOLD
            media = MediaIoBaseUpload(
                bin_stream,
                mimetype=mime_type,
                chunksize=CHUNK_SIZE if resumable else -1,
                resumable=resumable,
            )

            existing, from_cache = self._find_by_hash(path_hash)
            if existing:
                if not from_cache or self._is_active(existing.id):
                    try:
                        data = (
                            self.service.files()
                            .update(
                                fileId=existing.id,
                                body={
                                    "name": posix_path.name,
                                    "mimeType": mime_type,
                                    "appProperties": {PATH_HASH_KEY: path_hash},
                                },
                                fields=ITEM_FIELDS,
                                supportsAllDrives=True,
                                media_body=media,
                            )
                            .execute()
                        )
                        item = DriveItem.from_api(data)
                        self.cache.set_item(path_hash, item)
                        return item
                    except HttpError as exc:
                        if not is_not_found(exc):
                            raise

                self.cache.delete_item(path_hash)
                bin_stream.seek(0)

            parts = posix_path.parent.parts
            try:
                parent_id = self._ensure_folder_path(parts)
                data = self._create_file(
                    posix_path.name, mime_type, parent_id, path_hash, media
                )
            except HttpError as exc:
                if not is_not_found(exc) or not parts:
                    raise
                self.cache.invalidate_folder_chain(self.root_folder_id, parts)
                bin_stream.seek(0)
                parent_id = self._ensure_folder_path(parts)
                data = self._create_file(
                    posix_path.name, mime_type, parent_id, path_hash, media
                )

            item = DriveItem.from_api(data)
            self.cache.set_item(path_hash, item)
            return item

    def download(
        self,
        item: DriveItem,
        *,
        max_memory_size: int = SPOOL_THRESHOLD,
        chunk_size: int = CHUNK_SIZE,
    ) -> SpooledTemporaryFile[bytes]:
        with ExitStack() as stack:
            spool = stack.enter_context(
                SpooledTemporaryFile(max_size=max_memory_size, mode="w+b")
            )
            if item.size != 0:
                request = self.service.files().get_media(
                    fileId=item.id, supportsAllDrives=True
                )
                downloader = MediaIoBaseDownload(spool, request, chunksize=chunk_size)
                done = False
                try:
                    while not done:
                        _, done = downloader.next_chunk(num_retries=3)
                except HttpError as exc:
                    if is_not_found(exc) and item.path_hash:
                        self.cache.delete_item(item.path_hash)
                        raise FileNotFoundError(item.name) from exc
                    raise
                spool.seek(0)
            stack.pop_all()
            return spool

    def trash_by_path(self, path: str) -> bool:
        path_hash = hash_path(path)
        with self.cache.lock_path(path_hash):
            item, _ = self._find_by_hash(path_hash)
            if not item:
                return False
            try:
                self.service.files().update(
                    fileId=item.id,
                    body={"trashed": True},
                    supportsAllDrives=True,
                ).execute()
            except HttpError as exc:
                if not is_not_found(exc):
                    raise

            self.cache.delete_item(path_hash)
            return True
