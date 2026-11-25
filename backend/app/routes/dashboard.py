from fastapi import APIRouter, Depends

from ..db import db_session
from ..security import require_role
from ..services.matching import BLOOD_GROUPS, is_donor_eligible

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])


@router.get("")
def get_dashboard(user=Depends(require_role("admin", "coordinator"))):
    with db_session() as conn:
        donor_rows = conn.execute("SELECT * FROM donors").fetchall()
        eligible_count = sum(1 for d in donor_rows if is_donor_eligible(d))
        by_group = {g: 0 for g in BLOOD_GROUPS}
        for d in donor_rows:
            if d["blood_group"] in by_group:
                by_group[d["blood_group"]] += 1

        open_requests = conn.execute(
            "SELECT COUNT(*) FROM blood_requests WHERE status NOT IN ('Fulfilled','Closed')"
        ).fetchone()[0]
        total_bank_units = conn.execute(
            "SELECT COALESCE(SUM(units_available), 0) FROM blood_bank_inventory"
        ).fetchone()[0]
        active_banks = conn.execute(
            "SELECT COUNT(*) FROM blood_banks WHERE status = 'active'"
        ).fetchone()[0]
        alerts_sent = conn.execute(
            "SELECT COUNT(*) FROM request_alerts"
        ).fetchone()[0]
        audit = conn.execute(
            "SELECT actor_type, actor_id, action, entity_type, entity_id, created_at FROM audit_logs ORDER BY id DESC LIMIT 12"
        ).fetchall()

        return {
            "kpis": {
                "total_donors": len(donor_rows),
                "eligible_donors": eligible_count,
                "open_requests": open_requests,
                "active_blood_banks": active_banks,
                "total_bank_units": total_bank_units,
                "alerts_sent": alerts_sent,
            },
            "donors_by_group": by_group,
            "audit_logs": [dict(a) for a in audit],
        }
