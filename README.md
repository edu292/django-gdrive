# django-gdrive

Google Drive storage backends for Django 6+ using Google Service Account credentials. Supports both Google Workspace Shared Drives and shared user folders.

## Storage Backends

* **`GoogleDriveStorage`**: Streams uploads directly to Google Drive without touching local disk. Intended for archival files and admin-only assets. Exposes `web_view_link(name)` to open items in Google Drive's web UI.
* **`CachedGoogleDriveStorage`**: Saves files synchronously to local `MEDIA_ROOT` for immediate serving via `url(name)`, then offloads the Google Drive upload to a background job using `django.tasks` after database transaction commit. Automatically restores missing local files from Google Drive on `_open()`.

---

## Installation

```bash
pip install django-gdrive

```

Requires **Python 3.12+** and **Django 6.0+**.

---

## Google Cloud Setup

1. Create a project in [Google Cloud Console](https://console.cloud.google.com/) and enable the **Google Drive API**.
2. Create a **Service Account** and download its JSON key file.
3. Share your target Google Shared Drive (or folder) with the Service Account's email address (`...@...iam.gserviceaccount.com`) as **Content Manager** (or **Contributor** if permanent deletion is not needed).
4. Copy the folder or Shared Drive ID from its URL (`https://drive.google.com/drive/folders/<ROOT_FOLDER_ID>`).

*(Note: Service Accounts do not have personal storage quota on free `@gmail.com` drives; use a Workspace Shared Drive for binary uploads.)*

---

## Django Configuration

Configure `STORAGES` and `TASKS` in `settings.py`:

```python
GOOGLE_DRIVE_KEY_PATH = BASE_DIR / "credentials/gdrive-key.json"
GOOGLE_DRIVE_ROOT_FOLDER_ID = "your_shared_drive_or_folder_id"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
    "gdrive": {
        "BACKEND": "django_gdrive_storage.GoogleDriveStorage",
    },
    "cached_gdrive": {
        "BACKEND": "django_gdrive_storage.CachedGoogleDriveStorage",
    },
}

TASKS = {
    "default": {
        # Django 6 provides the task contract; configure a worker backend
        # (e.g., django-tasks database/RQ backend) for async execution in production.
        "BACKEND": "django.tasks.backends.immediate.ImmediateBackend",
    }
}

```

### Attaching to Models

Pass callable selectors to `FileField.storage` so storage clients are resolved lazily at runtime:

```python
from django.core.files.storage import storages
from django.db import models


def gdrive_storage():
    return storages["gdrive"]


def cached_gdrive_storage():
    return storages["cached_gdrive"]


class Document(models.Model):
    # Uploaded directly to Drive (admin/archival use)
    contract = models.FileField(
        upload_to="contracts/%Y/%m/",
        storage=gdrive_storage,
    )

    # Saved locally for fast public serving, synced to Drive in background
    preview = models.ImageField(
        upload_to="previews/%Y/%m/",
        storage=cached_gdrive_storage,
    )

```

### Exposing Google Drive Links in Django Admin

`GoogleDriveStorage.url()` raises `NotImplementedError` because Drive web links are UI pages rather than raw file URLs. Use `web_view_link(name)` on admin detail views:

```python
from django.contrib import admin
from django.utils.html import format_html
from .models import Document


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    readonly_fields = ("drive_link",)

    @admin.display(description="Google Drive")
    def drive_link(self, obj: Document) -> str:
        if not obj.contract:
            return "-"
        link = obj.contract.storage.web_view_link(obj.contract.name)
        if not link:
            return "Not found"
        return format_html('<a href="{}" target="_blank" rel="noopener">Open in Drive</a>', link)

```

---

## API Reference

### `GoogleDriveStorage(key_path=None, root_folder_id=None)`

* `save(name, content)` / `open(name, mode="rb")` / `exists(name)` / `delete(name)` / `size(name)`: Standard Django `Storage` interface.
* `web_view_link(name: str) -> str`: Returns the Google Drive browser URL (`webViewLink`) for `name`, or `""` if not found.
* `url(name: str)`: Raises `NotImplementedError`.

### `LocalFirstGoogleDriveStorage(..., storage_alias="gdrive_local_first", queue_name="default", location=None, base_url=None)`

Inherits from `GoogleDriveStorage` and wraps `django.core.files.storage.FileSystemStorage`:

* `save(name, content)`: Writes to `local_storage` and registers `transaction.on_commit()` to enqueue `sync_local_file_to_gdrive`.
* `open(name, mode="rb")`: Reads from `local_storage`; if missing on disk, downloads from Google Drive and repopulates the local file.
* `url(name)`: Delegates to `local_storage.url(name)` (`MEDIA_URL`).
* `delete(name)`: Deletes from both `local_storage` and Google Drive.

### `GDriveClient(key_path: str, root_folder_id: str)`

Low-level thread-safe Drive v3 client (isolates `httplib2` service instances per thread via `threading.local()`):

* `find_item(relative_path: str) -> DriveItem | None`: Resolves a POSIX path using filename search pruned by top-down folder traversal.
* `upload_stream(stream: BinaryIO, relative_path: str, mime_type: str) -> DriveItem`: Creates missing intermediate folders and performs a resumable upload.
* `download_bytes(item_id: str) -> bytes`: Downloads raw binary file contents.
* `delete_item(item_id: str) -> None`: Permanently deletes an item by ID.

### `DriveItem`

Fields: `id: str`, `name: str`, `mime_type: str`, `size: int`, `web_view_link: str`, `parent_id: str | None`, plus property `is_folder -> bool`.
