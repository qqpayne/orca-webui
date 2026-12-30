from sqlalchemy import func, select

from orca_server.models.attempts import Attempt
from orca_server.models.monitoring import MetricSample


def stored_final_metrics(db, attempt: Attempt):
    if attempt.finalized_at is None:
        return []
    latest_ids = select(func.max(MetricSample.id)).where(MetricSample.attempt_id == attempt.id,
                      MetricSample.kind.in_(["final_energy", "neb_barrier", "scan_completed", "opt_rms_gradient", "opt_max_gradient"])).group_by(MetricSample.kind)
    rows = db.scalars(select(MetricSample).where(MetricSample.id.in_(latest_ids)).order_by(MetricSample.kind))
    return [{"kind": row.kind, "value": row.value, "unit": row.unit, "stage": row.stage} for row in rows]
