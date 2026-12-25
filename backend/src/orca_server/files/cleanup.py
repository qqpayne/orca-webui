"""Reference-aware committed blob collection and staged physical cleanup."""
import logging

from sqlalchemy import exists, select

from orca_server.api.errors import ApiError
from orca_server.db import has_legacy_storage
from orca_server.models.jobs import Job, ManifestEntry
from orca_server.models.attempts import Attempt
from orca_server.models.storage import FileBlob, FileTransfer, LogStream

logger = logging.getLogger(__name__)


def referenced(db, blob_id) -> bool:
    return any(db.scalar(select(exists().where(column == blob_id))) for column in (
        ManifestEntry.blob_id, FileTransfer.blob_id, LogStream.final_blob_id,
    ))


def mark_deleting(db, blob_id) -> bool:
    blob = db.get(FileBlob, blob_id, with_for_update=True)
    if blob is None:
        return False
    if blob.state == 'deleting':
        if referenced(db, blob_id):
            raise ApiError(409, 'blob_referenced', 'Deleting object has a surviving reference')
        return True
    # Published transfer rows describe a past operation. Their current manifest entries,
    # if any, pin the blob; an in-progress transfer still pins it directly.
    if db.scalar(select(exists().where(ManifestEntry.blob_id == blob_id))) or db.scalar(select(exists().where(LogStream.final_blob_id == blob_id))):
        return False
    transfers = list(db.scalars(select(FileTransfer).where(FileTransfer.blob_id == blob_id)
                               .with_for_update(skip_locked=True)))
    for transfer in transfers:
        if transfer.state == 'abandoned' or transfer.published_revision is not None:
            transfer.blob_id = None
    db.flush()
    if referenced(db, blob_id):
        return False
    blob.state = 'deleting'
    return True


def collect_garbage(sessions, storage) -> int:
    """Commit the deleting marker before unlink. A crash leaves a recoverable marker."""
    with sessions.begin() as db:
        if not has_legacy_storage(db):
            return 0
        candidates = list(db.scalars(select(FileBlob.id).where(
            ~exists().where(ManifestEntry.blob_id == FileBlob.id),
            ~exists().where(LogStream.final_blob_id == FileBlob.id),
        )))
    removed = 0
    for blob_id in candidates:
        try:
            with sessions.begin() as db:
                marked = mark_deleting(db, blob_id)
            if not marked:
                continue
            with sessions.begin() as db:
                blob = db.get(FileBlob, blob_id, with_for_update=True)
                if blob is None:
                    continue
                if blob.state != 'deleting' or referenced(db, blob_id):
                    raise ApiError(409, 'blob_referenced', 'Blob deletion no longer safe')
                storage.abandon(blob_id)
                db.delete(blob)
                removed += 1
        except (OSError, ApiError) as exc:
            logger.warning('Blob cleanup deferred for %s (%s)', blob_id, type(exc).__name__)
    return removed


def cleanup_abandoned(sessions, storage):
    with sessions.begin() as db:
        if not has_legacy_storage(db):
            return
        ids = list(db.scalars(select(FileTransfer.id).where(FileTransfer.state == 'abandoned', FileTransfer.blob_id.is_(None))))
    for transfer_id in ids:
        try:
            with sessions.begin() as db:
                transfer = db.get(FileTransfer, transfer_id, with_for_update=True)
                if transfer and transfer.state == 'abandoned' and transfer.blob_id is None and db.get(FileBlob, transfer_id) is None:
                    storage.abandon(transfer_id)
                    owner_type = Job if transfer.owner_kind == 'draft' else Attempt
                    if db.get(owner_type, transfer.owner_uuid) is None:
                        db.delete(transfer)
        except OSError:
            logger.warning('Staging cleanup deferred for %s', transfer_id)


def cleanup_trash(sessions, root, volume_id):
    import os
    from shutil import rmtree
    import stat
    from uuid import UUID

    from orca_server.db import tree_lock
    from orca_server.files.paths import PathError, open_directory
    from orca_server.files.volume import open_volume
    from orca_server.models.jobs import OperationReceipt

    with sessions.begin() as db:
        tree_lock(db)
        open_volume(root, expected_id=volume_id)
        try:
            with open_directory(root, ".ops/trash") as directory:
                for name in os.listdir(directory):
                    try:
                        identity = UUID(name)
                    except ValueError:
                        continue
                    receipt = db.get(OperationReceipt, identity)
                    if receipt is None or receipt.volume_id != volume_id or receipt.kind not in {"delete_tree", "delete_input"}:
                        continue
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        rmtree(name, dir_fd=directory)
                    elif stat.S_ISREG(info.st_mode):
                        os.unlink(name, dir_fd=directory)
                os.fsync(directory)
        except PathError as exc:
            if not isinstance(exc.__cause__, FileNotFoundError):
                raise
