# django-gdrive

Google Drive storage backends for Django 6+ using Google Service Account credentials. Supports both Google Workspace Shared Drives and shared user folders.

## Storage Backends

* **`GoogleDriveStorage`**: Streams uploads directly to Google Drive. Intended for archival files and admin-only assets. `url` resolves to the web view link to open items in Google Drive's web UI.
* **`CachedGoogleDriveStorage`**: Saves files synchronously to local `MEDIA_ROOT` for immediate serving via `url(name)`, then offloads the Google Drive upload to a background job using `django.tasks` after database transaction commit. Automatically restores missing local files from Google Drive on `_open()`.

---

## Installation

```bash
pip install django-gdrive

```

Requires **Python 3.15+** and **Django 6.0+**.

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
GDRIVE_CREDENTIALS_FILE = BASE_DIR / "credentials/gdrive-key.json"
GDRIVE_ROOT_FOLDER_ID = "your_shared_drive_or_folder_id"
GDRIVE_SCOPE = "file"  # optional: "full" (default), "file", or "readonly"

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": "redis://127.0.0.1:6379/1",
    }
}

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "gdrive": {
        "BACKEND": "django_gdrive.GoogleDriveStorage",
    },
    "cached_gdrive": {
        "BACKEND": "django_gdrive.CachedGoogleDriveStorage",
        "OPTIONS": {
            "local_storage": "default",
            "cache": "default",
            "item_ttl": 300,
            "folder_ttl": 1800,
        },
    },
}

TASKS = {
    "default": {
        "BACKEND": "django.tasks.backends.immediate.ImmediateBackend",
    }
}
```

### Attaching to Models

Pass callable selectors to `FileField.storage` so storage clients are resolved lazily at runtime:

```python
from django.core.files.storage import storages
from django.db import models


def django_gdrive():
    return storages["gdrive"]


def cached_django_gdrive():
    return storages["cached_gdrive"]


class Document(models.Model):
    # Uploaded directly to Drive (admin/archival use)
    contract = models.FileField(
        upload_to="contracts/%Y/%m/",
        storage=django_gdrive,
    )

    # Saved locally for fast public serving, synced to Drive in background
    preview = models.ImageField(
        upload_to="previews/%Y/%m/",
        storage=cached_django_gdrive,
    )

```

## API Reference

* **`GoogleDriveStorage(credentials_file=None, root_folder_id=None, scope=None, cache="default", item_ttl=..., folder_ttl=...)`**
Standard Django `Storage` interface. `url(name)` returns `item.web_view_link`; `delete(name)` moves the file to trash in Drive and invalidates cache. Pass `item_ttl=None` or `folder_ttl=None` to cache indefinitely.
* **`CachedGoogleDriveStorage(*, local_storage="default", **kwargs)`**
Subclasses `GoogleDriveStorage`. `save()` writes locally and enqueues `sync_file_to_drive` on commit; `open()` and `url()` hydrate missing local files from Drive under a per-path lock; `delete()` removes the local file immediately and enqueues `delete_file` on commit.
* **`DriveClient(credentials_file, root_folder_id, *, scope=None, cache=None, namespace=None, item_ttl=..., folder_ttl=...)`**
Standalone client exposing `find_by_path(path)`, `upload(path, content, *, mime_type=None, size=None)`, `download(item)`, `trash_by_path(path)`, `invalidate_path(path)`, and `lock_path(path)`.
* **`DriveItem`**
Dataclass with `id`, `name`, `mime_type`, `size`, `parent_id`, `path_hash`, `trashed`, `is_folder`, and `web_view_link`.
