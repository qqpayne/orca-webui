"""Read-only verification of all committed blobs and published file references."""
import sys

from sqlalchemy import select

from orca_server.api.errors import ApiError
from orca_server.config import load_settings
from orca_server.db import has_legacy_storage, create_db_engine, session_factory
from orca_server.files.manifests import verify_input_files
from orca_server.files.metadata import AttemptRecord, JobRecord
from orca_server.files.paths import open_regular
from orca_server.files.recovery import read_operations
from orca_server.files.storage import Storage, sha256_stream
from orca_server.files.transfers import pending_draft_uploads
from orca_server.files.tree import scan_tree
from orca_server.files.volume import open_volume
from orca_server.models.attempts import Reservation
from orca_server.models.jobs import ManifestEntry, QueueEntry, StorageVolume, WAITING_STATES
from orca_server.models.storage import FileBlob, FileTransfer, LogStream


def verify_files(db, storage: Storage) -> int:
    if not has_legacy_storage(db):
        return 0
    references = set(db.scalars(select(ManifestEntry.blob_id).distinct()))
    references.update(db.scalars(select(FileTransfer.blob_id).where(FileTransfer.blob_id.is_not(None)).distinct()))
    references.update(db.scalars(select(LogStream.final_blob_id).where(LogStream.final_blob_id.is_not(None)).distinct()))
    verified = 0
    for blob in db.scalars(select(FileBlob).execution_options(yield_per=100)):
        if blob.state != 'committed':
            if blob.id in references:
                raise ValueError('Referenced blob is not committed')
            continue
        storage.verify(storage.blob_path(blob.id), blob.size_bytes, blob.sha256)
        references.discard(blob.id)
        verified += 1
    if references:
        raise ValueError('Blob references are missing')
    return verified


def verify_tree(db, root):
    import os

    volume = db.get(StorageVolume, 1)
    if volume is None:
        raise ValueError("Database is not linked to a filesystem volume")
    open_volume(root, expected_id=volume.id)
    entries = db.scalars(select(QueueEntry)).all()
    reservations = db.scalars(select(Reservation)).all()
    if any(row.volume_id != volume.id for row in (*entries, *reservations)):
        raise ValueError("An operational reference belongs to a different volume")
    index = scan_tree(root, volume.id, known_paths={
        **{row.job_id: row.last_path for row in entries},
        **{row.attempt_id: row.last_path for row in reservations},
    }, register=False)
    if index.diagnostics:
        path, reason = next(iter(index.diagnostics.items()))
        raise ValueError(f"{path}: {reason}")
    for row in entries:
        record = index.entries[row.job_id].record
        if not isinstance(record, JobRecord) or (row.position is not None) != (record.status in WAITING_STATES):
            raise ValueError(f"Queue state differs from {row.last_path}")
    for row in reservations:
        record = index.entries[row.attempt_id].record
        if (not isinstance(record, AttemptRecord) or record.finalized_at is not None or record.job_id != row.job_id
            or record.prepared_manifest_id != row.manifest_id or record.authorization_id != row.authorization_id
            or len(record.events) != row.last_event_seq):
            raise ValueError(f"Reservation differs from {row.last_path}")
        for channel in ("stdout", "stderr"):
            offset = getattr(row, f"{channel}_offset")
            if offset:
                with open_regular(root, f"{row.last_path}/logs/{channel}.log") as stream:
                    if os.fstat(stream.fileno()).st_size < offset:
                        raise ValueError(f"Missing committed {channel} bytes in {row.last_path}")
    for entry in index.entries.values():
        record = entry.record
        if isinstance(record, JobRecord):
            if record.manifest:
                verify_input_files(root, entry.path, record.manifest)
            for upload in pending_draft_uploads(root, record.id):
                if upload.committed_offset:
                    with open_regular(root, f"{upload.folder}/payload.part") as stream:
                        if os.fstat(stream.fileno()).st_size < upload.committed_offset:
                            raise ValueError(f"Missing committed upload bytes in {upload.folder}")
        if isinstance(record, AttemptRecord):
            for file in record.files:
                path = f"{entry.path}/{file.stored_path}"
                with open_regular(root, path) as stream:
                    if os.fstat(stream.fileno()).st_size != file.size_bytes or sha256_stream(stream) != file.sha256:
                        raise ValueError(f"Result does not match the saved inventory: {path}")
    for operation in read_operations(root, volume.id):
        if operation.stage == "conflict":
            raise ValueError(f"Unresolved filesystem operation {operation.path}: {operation.reason}")
    return volume.id


def main():
    settings = load_settings()
    engine = create_db_engine(settings)
    try:
        with session_factory(engine).begin() as db:
            print(f'Verified filesystem volume {verify_tree(db, settings.server.file_root)}')
            print(f'Verified {verify_files(db, Storage(settings.server.file_root))} committed objects')
    except (ApiError, ValueError, OSError, RuntimeError) as exc:
        print(f'File verification failed: {getattr(exc, "message", str(exc))}', file=sys.stderr)
        sys.exit(1)
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
