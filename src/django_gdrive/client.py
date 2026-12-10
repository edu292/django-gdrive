import hashlib
import io
import mimetypes
import threading
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

from django.core.files.base import File
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
ITEM_FIELDS = "id, name, mimeType, size, parents, trashed, appProperties"
PATH_HASH_KEY = "path_hash"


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
    trashed: bool = False
    path_hash: str | None = None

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
            trashed=bool(data.get("trashed", False)),
            path_hash=app_props.get(PATH_HASH_KEY),
        )


class DriveClient:
    def __init__(
        self,
        credentials_file: str,
        root_folder_id: str,
        *,
        scope: DriveScope | str | None = None,
    ) -> None:
        self.credentials_file = credentials_file
        self.root_folder_id = root_folder_id
        self.scope = DriveScope.resolve(scope)
        self._local = threading.local()

    @property
    def service(self) -> Any:
        if not hasattr(self._local, "service"):
            creds = service_account.Credentials.from_service_account_file(
                self.credentials_file,
                scopes=(self.scope.url,),
            )
            self._local.service = build(
                "drive", "v3", credentials=creds, cache_discovery=False
            )
        return self._local.service

    @staticmethod
    def normalize_path(path: str) -> PurePosixPath:
        cleaned = path.replace("\\", "/").lstrip("/")
        return PurePosixPath(cleaned)

    @staticmethod
    def _escape_query(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    def hash_path(self, path: str) -> str:
        normalized = str(self.normalize_path(path))
        scoped = f"{self.root_folder_id}:{normalized}"
        return hashlib.sha256(scoped.encode("utf-8")).hexdigest()

    @staticmethod
    def _stream_size(stream: io.BufferedIOBase | File) -> int | None:
        size = getattr(stream, "size", None)
        if isinstance(size, int):
            return size
        try:
            pos = stream.tell()
            stream.seek(0, io.SEEK_END)
            end = stream.tell()
            stream.seek(pos)
            return end
        except AttributeError, io.UnsupportedOperation, OSError:
            return None

    def find_by_path(self, path: str) -> DriveItem | None:
        return self.find_by_hash(self.hash_path(path))

    def find_by_hash(self, path_hash: str) -> DriveItem | None:
        query = (
            f"appProperties has {{ key='{PATH_HASH_KEY}' and value='{path_hash}' }} "
            "and trashed = false"
        )
        res = (
            self.service.files()
            .list(
                q=query,
                fields=f"files({ITEM_FIELDS})",
                pageSize=1,
                corpora="allDrives",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files = res.get("files") or []
        return DriveItem.from_api(files[0]) if files else None

    def ensure_folder_path(self, parts: tuple[str, ...]) -> str:
        parent_id = self.root_folder_id
        for folder_name in parts:
            escaped = self._escape_query(folder_name)
            query = (
                f"name = '{escaped}' and mimeType = '{FOLDER_MIME_TYPE}' "
                f"and '{self._escape_query(parent_id)}' in parents and trashed = false"
            )
            res = (
                self.service.files()
                .list(
                    q=query,
                    fields="files(id)",
                    pageSize=1,
                    corpora="allDrives",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            files = res.get("files") or []
            if files:
                parent_id = files[0]["id"]
            else:
                created = (
                    self.service.files()
                    .create(
                        body={
                            "name": folder_name,
                            "mimeType": FOLDER_MIME_TYPE,
                            "parents": [parent_id],
                        },
                        fields="id",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                parent_id = created["id"]
        return parent_id

    def upload(
        self,
        path: str,
        stream: io.BufferedIOBase | File,
    ) -> DriveItem:
        posix_path = self.normalize_path(path)
        resolved_hash = self.hash_path(path)
        mime_type = (
            mimetypes.guess_type(posix_path.name)[0] or "application/octet-stream"
        )

        size = self._stream_size(stream)
        is_empty = size == 0
        if not is_empty:
            stream.seek(0)
        media = (
            None
            if is_empty
            else MediaIoBaseUpload(stream, mimetype=mime_type, resumable=True)
        )

        existing = self.find_by_hash(resolved_hash)
        if existing:
            kwargs: dict[str, Any] = {
                "fileId": existing.id,
                "body": {
                    "name": posix_path.name,
                    "mimeType": mime_type,
                    "appProperties": {PATH_HASH_KEY: resolved_hash},
                },
                "fields": ITEM_FIELDS,
                "supportsAllDrives": True,
            }
            if media is not None:
                kwargs["media_body"] = media
            data = self.service.files().update(**kwargs).execute()
        else:
            parent_id = self.ensure_folder_path(posix_path.parent.parts)
            kwargs = {
                "body": {
                    "name": posix_path.name,
                    "mimeType": mime_type,
                    "parents": [parent_id],
                    "appProperties": {PATH_HASH_KEY: resolved_hash},
                },
                "fields": ITEM_FIELDS,
                "supportsAllDrives": True,
            }
            if media is not None:
                kwargs["media_body"] = media
            data = self.service.files().create(**kwargs).execute()

        return DriveItem.from_api(data)

    def download(self, item: DriveItem) -> bytes:
        buf = io.BytesIO()
        request = self.service.files().get_media(fileId=item.id, supportsAllDrives=True)
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    def trash_by_path(self, path: str) -> bool:
        item = self.find_by_path(path)
        if not item:
            return False
        self.service.files().update(
            fileId=item.id,
            body={"trashed": True},
            supportsAllDrives=True,
        ).execute()
        return True
