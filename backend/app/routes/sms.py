import hmac
import re
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from ..config import settings
from ..db import db_session, utcnow_iso, write_audit
from ..security import encrypt_phone, hash_phone, mask_phone, require_role
from ..services.matching import BLOOD_GROUPS, days_since_donation, is_donor_eligible

router = APIRouter(prefix="/api/v1/sms", tags=["sms"])


class InboundSMSPayload(BaseModel):
    from_phone: str = Field(..., min_length=10, max_length=20, pattern=r"^\+?[0-9 ()-]+$")
    body: str = Field(..., min_length=1, max_length=500)


@router.get("/logs")
def get_sms_logs(
    donor_id: Optional[str] = Query(None),
    user=Depends(require_role("admin", "coordinator")),
):
    with db_session() as conn:
        if donor_id:
            rows = conn.execute(
                "SELECT * FROM sms_logs WHERE donor_id = ? ORDER BY id ASC LIMIT 100",
                (donor_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sms_logs ORDER BY id DESC LIMIT 100"
            ).fetchall()
        return {"logs": [dict(r) for r in rows]}



@router.get("/config")
def sms_runtime_config(user=Depends(require_role("admin", "coordinator"))):
    return {"provider": settings.sms_provider, "simulator_enabled": settings.env != "production"}

@router.post("/webhook")
def inbound_sms_webhook(
    payload: InboundSMSPayload,
    x_hemolink_sms_token: Optional[str] = Header(None),
):
    """Inbound SMS command processor. Production requests require a shared webhook token."""
    if settings.env == "production":
        if not settings.sms_webhook_token or not x_hemolink_sms_token or not hmac.compare_digest(x_hemolink_sms_token, settings.sms_webhook_token):
            raise HTTPException(status_code=401, detail="Invalid SMS webhook credentials")
    now = utcnow_iso()
    p_hash = hash_phone(payload.from_phone)
    p_masked = mask_phone(payload.from_phone)
    text = payload.body.strip()
    upper = text.upper()

    with db_session() as conn:
        donor = conn.execute("SELECT * FROM donors WHERE phone_hash = ?", (p_hash,)).fetchone()
        donor_id = donor["id"] if donor else None

        conn.execute(
            """
            INSERT INTO sms_logs (donor_id, phone_masked, direction, body, created_at)
            VALUES (?, ?, 'inbound', ?, ?)
            """,
            (donor_id, p_masked, text, now),
        )

        # 1. Opt-out compliance
        if upper == "STOP":
            if donor:
                conn.execute("UPDATE donors SET opted_out = 1, available = 0, consent_given = 0 WHERE id = ?", (donor["id"],))
                conn.execute("UPDATE request_alerts SET status = 'EXPIRED' WHERE donor_id = ? AND status = 'SENT'", (donor["id"],))
                write_audit(conn, "sms", donor["id"], "SMS_OPT_OUT", "donor", donor["id"], {})
            reply = "You have been unsubscribed from HemoLink alerts. Reply START or AVAILABLE to rejoin."
            _log_outbound(conn, donor_id, p_masked, reply, None, now)
            return {"reply": reply}

        # 2. Unregistered number flow
        if not donor:
            if upper == "REGISTER":
                reply = "To register with HemoLink, reply: REGISTER Name, BloodGroup, 6-digitPIN (e.g. REGISTER Rahul, O+, 462001). By registering you consent to emergency donor alerts."
            elif upper.startswith("REGISTER "):
                parts = [p.strip() for p in text[9:].split(",")]
                if len(parts) >= 3 and parts[0] and parts[1].upper() in BLOOD_GROUPS and re.fullmatch(r"\d{6}", parts[2]):
                    new_id = f"D-{uuid.uuid4().hex[:6].upper()}"
                    bg = parts[1].upper()
                    conn.execute(
                        """
                        INSERT INTO donors
                        (id, name, blood_group, pin, phone_encrypted, phone_hash, phone_masked,
                         available, consent_given, consent_at, medical_cleared, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, NULL, 0, ?)
                        """,
                        (new_id, parts[0], bg, parts[2], encrypt_phone(payload.from_phone), p_hash, p_masked, now),
                    )
                    donor_id = new_id
                    write_audit(conn, "sms", new_id, "SMS_REGISTER", "donor", new_id, {"blood_group": bg, "pin": parts[2]})
                    reply = f"Registration received, {parts[0]}. Your donor profile is pending consent confirmation and blood-bank medical clearance. Reply CONSENT to confirm donor-alert consent. Reply STOP to opt out."
                else:
                    reply = "Could not parse details. Send: REGISTER Name, O+, 462001"
            else:
                reply = "Number not registered. Reply REGISTER to join HemoLink."
            _log_outbound(conn, donor_id, p_masked, reply, None, now)
            return {"reply": reply, "donor_id": donor_id}

        # 3. Registered donor commands: YES [REQ_ID] / NO [REQ_ID]
        m = re.match(r"^(YES|NO)(?:\s+(HL-[A-Z0-9]+))?$", upper)
        if m:
            decision, req_id = m.group(1), m.group(2)
            if req_id:
                alert = conn.execute(
                    """
                    SELECT a.id, a.request_id, r.units_required, r.units_reserved_from_bank, r.status AS req_status
                    FROM request_alerts a
                    JOIN blood_requests r ON r.id = a.request_id
                    WHERE a.donor_id = ? AND a.request_id = ? AND a.status = 'SENT'
                    """,
                    (donor["id"], req_id),
                ).fetchone()
            else:
                alert = conn.execute(
                    """
                    SELECT a.id, a.request_id, r.units_required, r.units_reserved_from_bank, r.status AS req_status
                    FROM request_alerts a
                    JOIN blood_requests r ON r.id = a.request_id
                    WHERE a.donor_id = ? AND a.status = 'SENT' AND r.status NOT IN ('Fulfilled','Closed')
                    ORDER BY a.sent_at DESC LIMIT 1
                    """,
                    (donor["id"],),
                ).fetchone()

            if not alert:
                reply = "No pending alert found. If you have a request ID, reply e.g. YES HL-2401."
            elif alert["req_status"] in ("Bank Reserved", "Fulfilled", "Closed"):
                reply = "This request is no longer seeking donor responses."
            elif not donor["consent_given"] or donor["opted_out"] or not donor["available"]:
                reply = "Your donor preference is not currently available. Reply AVAILABLE to re-enable alerts before responding."
            else:
                yes_count_before = conn.execute(
                    "SELECT COUNT(*) FROM request_alerts WHERE request_id = ? AND status = 'YES'",
                    (alert["request_id"],),
                ).fetchone()[0]
                if decision == "YES" and yes_count_before + alert["units_reserved_from_bank"] >= alert["units_required"]:
                    reply = "The required donor responses have already been received. Please wait for the coordinator."
                    _log_outbound(conn, donor["id"], p_masked, reply, alert["request_id"], now)
                    return {"reply": reply, "request_id": alert["request_id"], "decision": "CLOSED"}
                conn.execute(
                    "UPDATE request_alerts SET status = ?, responded_at = ? WHERE id = ?",
                    (decision, now, alert["id"]),
                )
                if decision == "YES":
                    yes_count = conn.execute(
                        "SELECT COUNT(*) FROM request_alerts WHERE request_id = ? AND status = 'YES'",
                        (alert["request_id"],),
                    ).fetchone()[0]
                    if yes_count + alert["units_reserved_from_bank"] >= alert["units_required"]:
                        conn.execute(
                            "UPDATE blood_requests SET status = 'Donors Found', updated_at = ? WHERE id = ?",
                            (now, alert["request_id"]),
                        )
                        conn.execute(
                            "UPDATE request_alerts SET status = 'EXPIRED' WHERE request_id = ? AND status = 'SENT'",
                            (alert["request_id"],),
                        )
                    reply = f"Confirmed for {alert['request_id']}. Please carry a valid ID to the blood bank for clinical screening and cross-match."
                else:
                    reply = f"Decline recorded for {alert['request_id']}. Thank you for responding."
                write_audit(conn, "sms", donor["id"], f"SMS_REPLY_{decision}", "blood_request", alert["request_id"], {})
                _log_outbound(conn, donor["id"], p_masked, reply, alert["request_id"], now)
                return {"reply": reply, "request_id": alert["request_id"], "decision": decision}

        if upper == "CONSENT":
            conn.execute(
                "UPDATE donors SET consent_given = 1, consent_at = ?, opted_out = 0, available = 0 WHERE id = ?",
                (now, donor["id"]),
            )
            reply = "Consent recorded. Your profile remains inactive until blood-bank medical clearance is verified."
        elif upper in ("AVAILABLE", "START"):
            conn.execute("UPDATE donors SET opted_out = 0, consent_given = 1, consent_at = COALESCE(consent_at, ?), available = 1 WHERE id = ?", (now, donor["id"]))
            reply = "Your alert preference is enabled. Medical clearance and donation cooldown still apply."
        elif upper == "UNAVAILABLE":
            conn.execute("UPDATE donors SET available = 0 WHERE id = ?", (donor["id"],))
            conn.execute("UPDATE request_alerts SET status = 'EXPIRED' WHERE donor_id = ? AND status = 'SENT'", (donor["id"],))
            reply = "You are now marked UNAVAILABLE."
        elif upper == "STATUS":
            elig = "Eligible" if is_donor_eligible(donor) else "Unavailable/Resting"
            days = days_since_donation(donor["last_donated_at"])
            rest_note = f" (last donated {days}d ago)" if days is not None else ""
            reply = f"{donor['name']}, {donor['blood_group']}, PIN {donor['pin']}. Status: {elig}{rest_note}."
        else:
            reply = "Commands: YES [REQ_ID], NO [REQ_ID], CONSENT, AVAILABLE, UNAVAILABLE, STATUS, STOP."

        _log_outbound(conn, donor["id"], p_masked, reply, None, now)
        return {"reply": reply}


def _log_outbound(conn, donor_id: Optional[str], phone_masked: str, body: str, request_id: Optional[str], now: str) -> None:
    conn.execute(
        """
        INSERT INTO sms_logs (donor_id, phone_masked, direction, body, request_id, created_at)
        VALUES (?, ?, 'outbound', ?, ?, ?)
        """,
        (donor_id, phone_masked, body, request_id, now),
    )
