from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import storages
from django.tasks import task


@task
def sync_file_to_drive(storage_alias: str, name: str) -> str | None:
    storage = storages[storage_alias]
    if not hasattr(storage, "push_local_to_drive"):
        raise ImproperlyConfigured(
            f"Storage '{storage_alias}' does not support push_local_to_drive()."
        )

    item = storage.push_local_to_drive(name)
    return item.id if item else None


@task
def delete_file(storage_alias: str, name: str) -> None:
    storage = storages[storage_alias]
    if hasattr(storage, "delete_remote"):
        storage.delete_remote(name)
    else:
        storage.delete(name)
