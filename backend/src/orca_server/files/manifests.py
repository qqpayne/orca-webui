"""Logical file manifests and pinned references."""

from contextlib import suppress
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from orca_server.api.errors import ApiError
from orca_server.db import utcnow
from orca_server.files.metadata import (
    JOB_RECORD, AttemptRecord, DependencyRecord, InputFile, InputManifest, JobRecord, Provenance, Record, RelativePath,
    read_record, revise, save_record,
)
from orca_server.files.paths import PathError, flat_input_path, input_path, open_directory, open_regular, service_name, validate_tree
from orca_server.files.storage import copy_regular, sha256_stream
from orca_server.models.jobs import Manifest, ManifestEntry
from orca_server.models.storage import FileBlob


def canonical_digest(document: dict) -> str:
    return sha256(json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def describe_input(root: Path, job_path: str, relative_path: str) -> InputFile:
    input_path(relative_path)
    with open_regular(root, f"{job_path}/{relative_path}") as stream:
        before = os.fstat(stream.fileno())
        digest = sha256_stream(stream)
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise PathError(f"Input changed while being read: {relative_path}")
    return InputFile(relative_path=relative_path, size_bytes=before.st_size, sha256=digest)


def draft_files(root: Path, job_path: str) -> tuple[InputFile, ...]:
    """Input files live directly in the calculation folder; subfolders are not inputs."""
    files = []
    with open_directory(root, job_path) as directory:
        for name in sorted(os.listdir(directory)):
            if service_name(name) or name.casefold() == "attempts":
                continue
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                continue
            files.append(describe_input(root, job_path, name))
    return tuple(sorted(files, key=lambda entry: entry.relative_path))


def verify_input_files(root: Path, job_path: str, manifest: InputManifest) -> None:
    for saved in manifest.files:
        try:
            actual = describe_input(root, job_path, saved.relative_path)
        except (OSError, PathError) as exc:
            raise ApiError(409, "input_unavailable", "A saved input file is unavailable", {
                "relative_path": saved.relative_path, "reason": str(exc),
            }) from exc
        if (saved.sha256, saved.size_bytes) != (actual.sha256, actual.size_bytes):
            raise ApiError(409, "input_changed", "A saved input file changed", {"relative_path": saved.relative_path})


def prepared_descriptor(manifest: InputManifest) -> dict:
    if not manifest.ready:
        raise ApiError(409, "input_not_prepared", "The input set is not ready")
    return {
        "manifest_id": str(manifest.id),
        "main_input_path": manifest.main_input_path,
        "entries": [
            {"entry_id": str(uuid5(manifest.id, entry.relative_path)), "relative_path": entry.relative_path,
             "size_bytes": entry.size_bytes, "sha256": entry.sha256}
            for entry in sorted(manifest.files, key=lambda item: item.relative_path)
        ],
    }


class Preparation(Record):
    job_id: UUID
    job_path: RelativePath
    job_revision: int
    manifest: InputManifest
    dependencies: tuple[DependencyRecord, ...]


def _plan_preparation(root: Path, job_path: str, record: JobRecord, index) -> Preparation:
    from orca_server.jobs.dependencies import resolve_tree_dependency

    files = list(record.manifest.files)
    declarations = []
    for dependency in record.dependencies:
        resolved = resolve_tree_dependency(index, dependency)
        declarations.append(DependencyRecord.model_validate({
            **dependency.model_dump(), "result_id": resolved.attempt.record.result_manifest_id,
        }))
        file = resolved.file
        files.append(InputFile(
            relative_path=dependency.target_path, size_bytes=file.size_bytes, sha256=file.sha256,
            source=Provenance(job_id=dependency.source_job_id, attempt_id=resolved.attempt.id,
                              file_id=file.id, relative_path=file.relative_path, sha256=file.sha256),
        ))
        if _existing_input(root, job_path, dependency.target_path) is not None:
            raise ApiError(409, "dependency_path_conflict", "Dependency destination is occupied", {
                "relative_path": dependency.target_path,
            })
    manifest = InputManifest(id=record.manifest.id, main_input_path=record.manifest.main_input_path,
                             files=tuple(files), ready=True)
    return Preparation(id=uuid4(), job_id=record.id, job_path=job_path, job_revision=record.revision,
                       manifest=manifest, dependencies=tuple(declarations))


def _existing_input(root: Path, job_path: str, path: str) -> InputFile | None:
    try:
        return describe_input(root, job_path, path)
    except PathError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise


def prepare_input_files(root: Path, job_path: str, record: JobRecord, index) -> JobRecord:
    """Publish physical dependency copies under the job locks before dispatch."""
    if record.manifest is None:
        raise ApiError(409, "inputs_not_frozen", "Calculation input files are not frozen")
    path = f".ops/prepare-{record.id}.json"
    if record.manifest.ready:
        verify_input_files(root, job_path, record.manifest)
        _remove_preparation(root, record.id)
        return record
    verify_input_files(root, job_path, record.manifest)
    try:
        plan = read_record(root, path, Preparation)
    except FileNotFoundError:
        plan = _plan_preparation(root, job_path, record, index)
        save_record(root, path, plan)
    if ((plan.job_id, plan.job_path, plan.manifest.id) != (record.id, job_path, record.manifest.id)
        or plan.job_revision > record.revision
        or tuple(file for file in plan.manifest.files if not file.source) != record.manifest.files):
        raise ApiError(409, "preparation_conflict", "Saved preparation refers to a different calculation revision")
    for file in plan.manifest.files:
        source = file.source
        if source is None:
            continue
        observed = _existing_input(root, job_path, file.relative_path)
        if observed is not None:
            if (observed.size_bytes, observed.sha256) != (file.size_bytes, file.sha256):
                raise ApiError(409, "dependency_path_conflict", "Dependency destination changed", {
                    "relative_path": file.relative_path,
                })
            continue
        attempt = index.get(source.attempt_id)
        original = None
        if attempt and isinstance(attempt.record, AttemptRecord):
            original = next((entry for entry in attempt.record.files if entry.id == source.file_id), None)
        if original is None or original.sha256 != source.sha256:
            raise ApiError(409, "source_file_missing", "The saved source result is unavailable", {
                "source_job_id": str(source.job_id), "source_path": source.relative_path,
            })
        target = f"{job_path}/{file.relative_path}"
        with open_directory(root, target.rpartition("/")[0], create=True):
            pass
        try:
            copy_regular(root, f"{attempt.path}/{original.stored_path}", target, size=file.size_bytes, digest=file.sha256)
        except (FileNotFoundError, PathError) as exc:
            raise ApiError(409, "source_file_unavailable", "A saved result could not be copied", {
                "source_job_id": str(source.job_id), "source_path": source.relative_path, "reason": str(exc),
            }) from exc
    verify_input_files(root, job_path, plan.manifest)
    updated = revise(record, manifest=plan.manifest, dependencies=plan.dependencies, updated_at=utcnow())
    save_record(root, f"{job_path}/{JOB_RECORD}", updated, expected_revision=record.revision)
    _remove_preparation(root, record.id)
    return updated


def _remove_preparation(root: Path, job_id: UUID) -> None:
    with open_directory(root, ".ops") as directory:
        with suppress(FileNotFoundError):
            os.unlink(f"prepare-{job_id}.json", dir_fd=directory)
            os.fsync(directory)


def lock_blobs(db: Session, ids) -> dict[UUID, FileBlob]:
    ids = set(ids)
    if not ids:
        return {}
    blobs = db.scalars(select(FileBlob).where(FileBlob.id.in_(ids)).order_by(FileBlob.id).with_for_update()).all()
    if len(blobs) != len(ids) or any(blob.state != "committed" for blob in blobs):
        raise ApiError(409, "blob_unavailable", "One or more file objects are unavailable")
    return {blob.id: blob for blob in blobs}


def entries(db: Session, manifest_id: UUID | None):
    return db.execute(
        select(ManifestEntry, FileBlob).join(FileBlob, ManifestEntry.blob_id == FileBlob.id)
        .where(ManifestEntry.manifest_id == manifest_id).order_by(ManifestEntry.relative_path, ManifestEntry.file_kind)
    ).all()


def entry_info(entry: ManifestEntry, blob: FileBlob) -> dict:
    info = {"id": entry.id, "relative_path": entry.relative_path, "kind": entry.file_kind,
            "size_bytes": blob.size_bytes, "sha256": blob.sha256}
    if entry.source_job_uuid is not None:
        info["provenance"] = {"source_job_uuid": entry.source_job_uuid, "source_attempt_uuid": entry.source_attempt_uuid,
                              "source_path": entry.source_path, "source_digest": entry.source_digest}
    return info


def input_descriptor(db: Session, manifest: Manifest, main_input_path: str) -> dict:
    return {
        "manifest_id": str(manifest.id),
        "main_input_path": main_input_path,
        "entries": [
            {"entry_id": str(entry.id), "relative_path": entry.relative_path, "size_bytes": blob.size_bytes, "sha256": blob.sha256}
            for entry, blob in entries(db, manifest.id)
        ],
    }


def result_descriptor(declared_entries: list[dict], diagnostics: list[dict]) -> dict:
    return {
        "entries": sorted(declared_entries, key=lambda item: (item["kind"], item["relative_path"])),
        "diagnostics": sorted(diagnostics, key=lambda item: (item["code"], item.get("relative_path", ""), item["message"])),
    }


def clone_input(db: Session, source_id: UUID, job_id: UUID, kind: str, main_input_path: str, aliases: list[dict] | None = None) -> Manifest:
    source = entries(db, source_id)
    aliases = aliases or []
    try:
        flat_input_path(main_input_path)
        for entry, _blob in source:
            flat_input_path(entry.relative_path)
        for alias in aliases:
            flat_input_path(alias["relative_path"])
    except PathError as exc:
        raise ApiError(422, "invalid_input_path", str(exc)) from exc
    validate_tree([entry.relative_path for entry, _ in source] + [alias["relative_path"] for alias in aliases])
    lock_blobs(db, [blob.id for _, blob in source] + [alias["blob_id"] for alias in aliases])
    manifest = Manifest(id=uuid4(), kind=kind, job_id=job_id)
    db.add(manifest)
    db.flush()
    for entry, blob in source:
        db.add(ManifestEntry(
            manifest_id=manifest.id, relative_path=entry.relative_path, file_kind="input", blob_id=blob.id,
            source_job_uuid=entry.source_job_uuid, source_attempt_uuid=entry.source_attempt_uuid,
            source_path=entry.source_path, source_digest=entry.source_digest,
        ))
    for alias in aliases:
        db.add(ManifestEntry(manifest_id=manifest.id, file_kind="input", **alias))
    db.flush()
    manifest.digest = canonical_digest(input_descriptor(db, manifest, main_input_path))
    manifest.sealed_at = utcnow()
    return manifest


def publish_draft(db: Session, manifest_id: UUID, path: str, blob_id: UUID) -> ManifestEntry:
    manifest = db.get(Manifest, manifest_id)
    if manifest is None or manifest.kind != "draft" or manifest.sealed_at is not None:
        raise ApiError(409, "immutable_manifest", "Input manifest is frozen")
    existing = db.scalars(select(ManifestEntry).where(ManifestEntry.manifest_id == manifest_id)).all()
    previous = next((entry for entry in existing if entry.relative_path == path), None)
    try:
        flat_input_path(path)
        validate_tree([entry.relative_path for entry in existing if entry != previous] + [path])
    except PathError as exc:
        raise ApiError(422, "path_conflict", str(exc)) from None
    lock_blobs(db, [blob_id] + ([previous.blob_id] if previous else []))
    if previous is not None:
        db.delete(previous)
        db.flush()
    entry = ManifestEntry(manifest_id=manifest_id, relative_path=path, file_kind="input", blob_id=blob_id)
    db.add(entry)
    db.flush()
    return entry


def remove_draft_entry(db: Session, manifest_id: UUID, entry_id: UUID) -> None:
    entry = db.get(ManifestEntry, entry_id)
    if entry is None or entry.manifest_id != manifest_id:
        raise ApiError(404, "entry_not_found", "File not found")
    lock_blobs(db, [entry.blob_id])
    db.delete(entry)
