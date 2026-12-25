from sqlalchemy import func, select

from orca_server.api.computers import computer_info
from orca_server.db import has_legacy_storage
from orca_server.jobs.drafts import job_info
from orca_server.models.identity import Computer
from orca_server.models.jobs import Job, TERMINAL_STATES


def dashboard(db, heartbeat: int, index=None) -> dict:
    active = ('preparing', 'running', 'transferring_results')
    from orca_server.files.metadata import JobRecord

    tree = [item for item in index.entries.values() if isinstance(item.record, JobRecord)
            and not item.archived and item.id not in index.unavailable] if index else []
    visible = Job.archived_at.is_(None)
    def count(states):
        legacy = db.scalar(select(func.count()).select_from(Job).where(visible, Job.state.in_(states))) if has_legacy_storage(db) else 0
        return legacy + sum(item.record.status in states for item in tree)
    active_jobs = db.scalars(select(Job).where(visible, Job.state.in_(active)).order_by(Job.updated_at.desc())).all() if has_legacy_storage(db) else []
    latest = db.scalars(select(Job).where(visible, Job.state.in_(TERMINAL_STATES)).order_by(Job.updated_at.desc()).limit(10)).all() if has_legacy_storage(db) else []
    active_rows = [job_info(db, job) for job in active_jobs]
    active_rows.extend(tree_job_info(db, index, item) for item in tree if item.record.status in active)
    result_rows = [job_info(db, job) for job in latest]
    result_rows.extend(tree_job_info(db, index, item) for item in tree if item.record.status in TERMINAL_STATES)
    return {"active_jobs": sorted(active_rows, key=lambda item: item["updated_at"], reverse=True),
            "counts": {"waiting": count(("queued", "waiting_dependency")), "blocked": count(("blocked",)),
                       "completed": count(TERMINAL_STATES)},
            "latest_results": sorted(result_rows, key=lambda item: item["updated_at"], reverse=True)[:10],
            "computers": [computer_info(db, computer, heartbeat, index) for computer in db.scalars(
                select(Computer).where(Computer.archived_at.is_(None)).order_by(Computer.name))]}



def tree_dependencies(index, record):
    return [
        {"id": item.id, "source_job_id": item.source_job_id if item.source_job_id in index.entries else None,
         "source_job_uuid": item.source_job_id,
         "source_job_label": index.entries[item.source_job_id].name if item.source_job_id in index.entries else str(item.source_job_id),
         "source_path": item.source_path, "target_path": item.declared_target_path or item.target_path,
         "canonical_target_path": item.target_path}
        for item in record.dependencies
    ]


def tree_job_info(db, index, entry):
    from orca_server.db import utcnow
    from orca_server.files.metadata import AttemptRecord
    from orca_server.models.attempts import Reservation
    from orca_server.models.jobs import QueueEntry

    job = entry.record
    slot = db.get(QueueEntry, job.id)
    parent = index.entries.get(job.project_id)
    latest = index.entries.get(job.latest_attempt_id)
    latest = latest.record if latest and isinstance(latest.record, AttemptRecord) else None
    active = db.get(Reservation, latest.id) if latest and latest.finalized_at is None else None
    attempts = sorted((item.record for item in index.entries.values()
                       if item.parent_id == entry.id and isinstance(item.record, AttemptRecord)), key=lambda item: item.number)
    return {
        "id": job.id, "title": entry.name, "project_id": job.project_id, "project_name": parent.name if parent else "",
        "author": job.author.model_dump() if job.author else None, "created_at": job.created_at, "updated_at": job.updated_at,
        "state": job.status, "revision": job.revision, "computer_id": slot.computer_id if slot else (latest.computer_id if latest else None),
        "queue_position": slot.position if slot else None, "archived_at": job.updated_at if entry.archived else None,
        "relative_path": entry.relative_path, "archived": entry.archived,
        "latest_attempt_id": job.latest_attempt_id, "main_input_path": job.main_input_path,
        "draft_manifest_id": None, "frozen_manifest_id": job.manifest.id if job.manifest else None,
        "prepared_manifest_id": job.manifest.id if job.manifest and job.manifest.ready else None,
        "dependencies": tree_dependencies(index, job),
        "attempts": [
            {"id": item.id, "number": item.number, "job_id": item.job_id, "computer_id": item.computer_id,
             "state": item.state, "accepted_at": item.accepted_at, "started_at": item.started_at,
             "process_finished_at": item.process_finished_at, "finalized_at": item.finalized_at,
             "orca_version": item.orca_version, "technical_status": item.technical_status,
             "resources": {"nprocs": item.nprocs, "memory_budget_mib": item.memory_budget_mib, "maxcore_mib": item.maxcore_mib},
             "stop_pending": bool(active and active.attempt_id == item.id and active.stop_command_id)}
            for item in attempts
        ],
        "final_metrics": latest.final_metrics if latest else [], "termination_reason": latest.termination_reason if latest else None,
        "finalized_at": latest.finalized_at if latest else None, "started_at": latest.started_at if latest else None,
        "process_finished_at": latest.process_finished_at if latest else None,
        "elapsed_seconds": max(0, ((latest.process_finished_at or utcnow()) - latest.started_at).total_seconds())
        if latest and latest.started_at else None,
        "stop_pending": bool(active and active.stop_command_id), "block_reason": job.block_reason,
        "storage_reason": job.reason,
    }
