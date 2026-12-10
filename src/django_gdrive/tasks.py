from django.core.files.storage import storages
from django.tasks import task


@task
def sync_file_to_drive(storage_alias: str, name: str) -> str | None:
    backend = storages[storage_alias]
    item = backend.push_local_to_drive(name)
    return item.id if item else None


@task
def delete_file(storage_alias: str, name: str) -> None:
    backend = storages[storage_alias]
    backend._delete(name)
