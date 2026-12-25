"""Interactive reconciliation of a computer's server and agent state."""
import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import sys
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from orca_server.api.errors import ApiError
from orca_server.config import load_settings
from orca_server.db import create_db_engine, queue_lock, session_factory, tree_lock
from orca_server.jobs.audit import audit
from orca_server.jobs.dispatch import reservation
from orca_server.jobs.queue import get_computer
from orca_server.models.attempts import AttemptReceipt, Reservation
from orca_server.files.metadata import ATTEMPT_RECORD, AttemptRecord, read_record
from orca_server.files.volume import open_volume
from orca_server.models.identity import User


@dataclass(frozen=True)
class ComputerSnapshot:
    name: str
    installation_id: UUID | None
    attempt_id: UUID | None
    authorization_id: UUID | None
    attempt_state: str | None
    queue_revision: int
    reconciliation_required: bool
    reason: str | None


class AgentReport(BaseModel):
    model_config = ConfigDict(extra='allow')

    installation_id: UUID
    computer_id: UUID | None
    last_receipt_id: UUID | None
    active_attempt_id: UUID | None
    authorization_id: UUID | None
    active_unit: StrictBool
    active_units: list[str]


def require_author(db, username: str) -> UUID:
    author_id = db.scalar(select(User.id).where(User.username == username, User.active))
    if author_id is None:
        raise ApiError(403, 'unknown_author', 'Pass the username of an active app user as --author')
    return author_id


def inspect_computer(db, computer, root) -> ComputerSnapshot:
    active = reservation(db, computer.id)
    if active is None:
        row = db.scalar(select(Reservation).where(Reservation.computer_id == computer.id))
        if row:
            open_volume(root, expected_id=row.volume_id)
            active = read_record(root, f"{row.last_path}/{ATTEMPT_RECORD}", AttemptRecord)
            if active.id != row.attempt_id or active.authorization_id != row.authorization_id:
                raise ApiError(409, "reservation_conflict", "Filesystem launch identity differs from PostgreSQL")
    return ComputerSnapshot(
        name=computer.name,
        installation_id=computer.installation_id,
        attempt_id=active.id if active else None,
        authorization_id=active.authorization_id if active else None,
        attempt_state=active.state if active else None,
        queue_revision=computer.queue_revision,
        reconciliation_required=computer.reconciliation_required,
        reason=computer.reconciliation_reason,
    )


def read_agent_report() -> AgentReport:
    print('On the agent, stop the polling service with sudo orca-agent stop and preserve a copy of the local data.')
    print('Run sudo orca-agent reconcile --inspect on that machine.')
    print('Paste the JSON report below, then press Enter on an empty line.')
    lines = []
    for line in iter(input, ''):
        lines.append(line)
    try:
        return AgentReport.model_validate_json('\n'.join(lines))
    except ValidationError as exc:
        raise ValueError('Paste the complete JSON output of orca-agent reconcile --inspect') from exc


def reconciliation_mode(computer_id: UUID, snapshot: ComputerSnapshot, report: AgentReport) -> str:
    if report.computer_id not in (None, computer_id):
        raise ApiError(409, 'wrong_computer', 'The report belongs to a different computer')
    if report.active_unit != bool(report.active_units):
        raise ApiError(409, 'invalid_units', 'The reported systemd unit status is inconsistent')
    if snapshot.attempt_id is None:
        if report.active_attempt_id is not None or report.active_unit:
            raise ApiError(409, 'unsafe_rebind', 'The agent has a local attempt or an active systemd unit')
        return 'rebind-idle'

    expected_unit = f'orca-attempt@{snapshot.attempt_id}.service'
    if (report.computer_id != computer_id or report.installation_id != snapshot.installation_id
            or report.active_attempt_id != snapshot.attempt_id or report.authorization_id != snapshot.authorization_id
            or any(unit != expected_unit for unit in report.active_units)):
        raise ApiError(409, 'unsafe_resume', 'Restore the original installation and matching attempt journal, then inspect again')
    return 'resume-known'


def verify_receipt(db, computer_id: UUID, report: AgentReport) -> None:
    if report.last_receipt_id is None:
        return
    receipt = db.get(AttemptReceipt, report.last_receipt_id)
    if receipt is None or (receipt.computer_id, receipt.installation_id) != (computer_id, report.installation_id):
        raise ApiError(409, 'unknown_receipt', 'Verify the last receipt on the idle agent with orca-agent reconcile --receipt, then inspect again')


def apply_reconciliation(db, computer_id: UUID, author: str, snapshot: ComputerSnapshot, report: AgentReport, reason: str, root) -> None:
    tree_lock(db)
    queue_lock(db)
    author_id = require_author(db, author)
    computer = get_computer(db, computer_id)
    current = inspect_computer(db, computer, root)
    if current != snapshot or not current.reconciliation_required:
        raise ApiError(409, 'reconciliation_conflict', 'Computer state changed during review. Run reconciliation again')
    mode = reconciliation_mode(computer_id, current, report)
    verify_receipt(db, computer_id, report)
    if mode == 'rebind-idle' and computer.installation_id != report.installation_id:
        computer.installation_id = report.installation_id
        computer.last_seen_at = None
    computer.reconciliation_required = False
    computer.reconciliation_reason = None
    computer.health_message = None
    computer.queue_revision += 1
    report_data = json.dumps(report.model_dump(mode='json'), sort_keys=True, separators=(',', ':'))
    audit(db, author_id, 'computer', computer.id, 'reconcile', mode=mode, reason=reason,
          old_installation=str(snapshot.installation_id) if snapshot.installation_id else None,
          installation=str(report.installation_id),
          attempt_id=str(report.active_attempt_id) if report.active_attempt_id else None,
          last_receipt_id=str(report.last_receipt_id) if report.last_receipt_id else None,
          active_units=report.active_units, protected_copy_verified=True,
          journal_verified=mode == 'resume-known', old_installation_inactive=mode == 'rebind-idle',
          evidence_sha256=sha256(report_data.encode()).hexdigest())


def reconcile(sessions, computer_id: UUID, author: str, root) -> None:
    with sessions.begin() as db:
        tree_lock(db)
        queue_lock(db)
        require_author(db, author)
        snapshot = inspect_computer(db, get_computer(db, computer_id), root)
    if not snapshot.reconciliation_required:
        print(f'{snapshot.name} does not require reconciliation.')
        return

    print(f'Computer {snapshot.name} ({computer_id}) requires reconciliation ({snapshot.reason}).')
    print(f"Server installation {snapshot.installation_id or 'none'}")
    print(f"Server attempt {snapshot.attempt_id or 'none'}")
    report = read_agent_report()
    mode = reconciliation_mode(computer_id, snapshot, report)
    with sessions.begin() as db:
        verify_receipt(db, computer_id, report)

    print(f"Agent last receipt {report.last_receipt_id or 'none'}")
    if mode == 'resume-known':
        print(f'Resume exchange for attempt {report.active_attempt_id} on installation {report.installation_id}.')
        print(f"Active systemd units: {', '.join(report.active_units) or 'none'}.")
        print('Before confirming, verify that polling is stopped and check the local copy, journal, and process state.')
    else:
        if snapshot.installation_id == report.installation_id:
            print(f'Keep installation {report.installation_id} and clear its reconciliation hold.')
        else:
            print(f"Bind installation {report.installation_id} in place of {snapshot.installation_id or 'none'}.")
        print('The next poll may receive a queued job.')
        print('Before confirming, verify that polling is stopped, the local copy is intact, and no process remains on the old installation.')
    reason = input('Reason: ').strip()
    if not reason:
        raise ValueError('Enter a reason for reconciliation')
    if input('Apply and clear the reconciliation hold? [y/N] ').strip().lower() not in ('y', 'yes'):
        print('Reconciliation cancelled.')
        return

    with sessions.begin() as db:
        apply_reconciliation(db, computer_id, author, snapshot, report, reason, root)
    print('Reconciliation applied. Start the agent with sudo orca-agent start and verify its next poll in Computers.')


def main():
    parser = argparse.ArgumentParser(description='ORCA server administration')
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('reconcile', help='Review and reconcile an agent report interactively')
    command.add_argument('--computer', type=UUID, required=True)
    command.add_argument('--author', required=True, help='Active app username for the audit record')
    args = parser.parse_args()
    engine = None
    try:
        settings = load_settings()
        engine = create_db_engine(settings)
        reconcile(session_factory(engine), args.computer, args.author, settings.server.file_root)
    except (EOFError, KeyboardInterrupt):
        print('Reconciliation cancelled.', file=sys.stderr)
        sys.exit(1)
    except ApiError as exc:
        print(f'Reconciliation rejected ({exc.code}): {exc.message}', file=sys.stderr)
        sys.exit(1)
    except ValueError as exc:
        print(f'Reconciliation failed: {exc}', file=sys.stderr)
        sys.exit(1)
    except (OSError, SQLAlchemyError) as exc:
        print(f'Reconciliation failed ({type(exc).__name__})', file=sys.stderr)
        sys.exit(1)
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == '__main__':
    main()
