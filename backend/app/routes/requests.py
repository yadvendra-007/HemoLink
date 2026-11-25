import re
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..config import settings
from ..db import db_session, utcnow_iso, write_audit
from ..security import decrypt_phone, require_role
from ..services.matching import (
    BLOOD_GROUPS,
    find_matching_blood_banks,
    find_matching_donors,
    is_donor_eligible,
)
from ..services.sms_gateway import sms_gateway

router = APIRouter(prefix="/api/v1/requests", tags=["requests"])
COMPONENTS = {"WB", "PRBC", "FFP", "PLT"}
URGENCIES = {"Critical", "High", "Normal"}
STATUSES = {"Searching", "Notified", "Bank Reserved", "Donors Found", "Fulfilled", "Closed"}


class BloodRequestCreate(BaseModel):
    hospital_name: str = Field(..., min_length=2, max_length=120)
    blood_group: str
    component: str = "PRBC"
    units_required: int = Field(1, ge=1, le=20)
    location: str = Field(..., min_length=3, max_length=250)
    pin: Optional[str] = Field(None, pattern=r"^\d{6}$")
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lon: Optional[float] = Field(None, ge=-180, le=180)
    urgency: str = "High"
    clinical_notes: str = Field("", max_length=1000)
    blood_bank_id: Optional[str] = None


class NotifyDonorsPayload(BaseModel):
    donor_ids: List[str] = Field(..., min_length=1, max_length=100)


class StatusUpdatePayload(BaseModel):
    status: str


@router.get("")
def list_requests(
    q: str = Query(""),
    user=Depends(require_role("admin", "blood_bank", "coordinator")),
):
    with db_session() as conn:
        if user["role"] == "blood_bank":
            if not user.get("blood_bank_id"):
                raise HTTPException(status_code=403, detail="Blood bank account is not linked to a bank")
            rows = conn.execute(
                """SELECT r.*, b.name AS blood_bank_name FROM blood_requests r
                   LEFT JOIN blood_banks b ON b.id = r.blood_bank_id
                   WHERE r.blood_bank_id = ? ORDER BY r.created_at DESC""",
                (user["blood_bank_id"],),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT r.*, b.name AS blood_bank_name FROM blood_requests r
                   LEFT JOIN blood_banks b ON b.id = r.blood_bank_id
                   ORDER BY r.created_at DESC"""
            ).fetchall()
        alert_rows = conn.execute(
            "SELECT request_id, status FROM request_alerts"
        ).fetchall()
        counts = {}
        for a in alert_rows:
            c = counts.setdefault(a["request_id"], {"notified": 0, "yes": 0, "no": 0})
            c["notified"] += 1
            if a["status"] == "YES":
                c["yes"] += 1
            elif a["status"] == "NO":
                c["no"] += 1

        needle = q.strip().lower()
        items = []
        for r in rows:
            if needle and needle not in f"{r['id']} {r['blood_group']} {r['location']} {r['hospital_name']} {r['status']}".lower():
                continue
            c = counts.get(r["id"], {"notified": 0, "yes": 0, "no": 0})
            items.append({**dict(r), **c})
        return {"requests": items}


@router.post("", status_code=201)
def create_request(
    body: BloodRequestCreate,
    user=Depends(require_role("admin", "coordinator")),
):
    bg = body.blood_group.upper().strip()
    comp = body.component.upper().strip()
    if bg not in BLOOD_GROUPS or comp not in COMPONENTS:
        raise HTTPException(status_code=400, detail="Invalid blood group or component")
    if body.urgency not in URGENCIES:
        raise HTTPException(status_code=400, detail="Invalid urgency")
    if (body.lat is None) != (body.lon is None):
        raise HTTPException(status_code=400, detail="Latitude and longitude must be supplied together")
    pin = (body.pin or "").strip()
    if not pin:
        m = re.search(r"\b\d{6}\b", body.location)
        pin = m.group(0) if m else ""
    if not re.fullmatch(r"\d{6}", pin):
        raise HTTPException(status_code=400, detail="A valid 6-digit PIN is required for matching")
    if body.blood_bank_id:
        with db_session() as conn:
            bank = conn.execute("SELECT id FROM blood_banks WHERE id = ? AND status = 'active'", (body.blood_bank_id,)).fetchone()
            if not bank:
                raise HTTPException(status_code=400, detail="Selected blood bank does not exist or is inactive")

    req_id = f"HL-{uuid.uuid4().hex[:6].upper()}"
    now = utcnow_iso()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO blood_requests
            (id, hospital_name, blood_bank_id, blood_group, component, units_required, units_reserved_from_bank,
             location, pin, lat, lon, urgency, status, clinical_notes, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 'Searching', ?, ?, ?, ?)
            """,
            (
                req_id,
                body.hospital_name.strip(),
                body.blood_bank_id,
                bg,
                comp,
                body.units_required,
                body.location.strip(),
                pin,
                body.lat,
                body.lon,
                body.urgency,
                body.clinical_notes.strip(),
                user["sub"],
                now,
                now,
            ),
        )
        write_audit(conn, "user", user["sub"], "CREATE_REQUEST", "blood_request", req_id, {"blood_group": bg, "units": body.units_required})
        return {"id": req_id, "status": "Searching"}


@router.get("/match")
def match_two_tier(
    blood_group: str = Query(...),
    component: str = Query("PRBC"),
    pin: str = Query(...),
    include_compatible: bool = Query(False),
    request_id: Optional[str] = Query(None),
    user=Depends(require_role("admin", "coordinator")),
):
    bg = blood_group.upper().strip()
    comp = component.upper().strip()
    if bg not in BLOOD_GROUPS:
        raise HTTPException(status_code=400, detail="Invalid blood group")
    if comp not in COMPONENTS:
        raise HTTPException(status_code=400, detail="Invalid component")
    if not re.fullmatch(r"\d{6}", pin.strip()):
        raise HTTPException(status_code=400, detail="PIN must be 6 digits")

    with db_session() as conn:
        lat = lon = None
        if request_id:
            req = conn.execute("SELECT lat, lon FROM blood_requests WHERE id = ?", (request_id,)).fetchone()
            if req:
                lat, lon = req["lat"], req["lon"]

        banks = find_matching_blood_banks(conn, bg, comp, pin, include_compatible, lat, lon)
        donor_result = find_matching_donors(conn, bg, pin, include_compatible, lat, lon, request_id, comp)
        return {
            "blood_banks": banks,
            "donors": donor_result["donors"],
            "excluded_donors": donor_result["excluded_count"],
        }


@router.post("/{request_id}/notify")
def notify_donors(
    request_id: str,
    body: NotifyDonorsPayload,
    user=Depends(require_role("admin", "coordinator")),
):
    now = utcnow_iso()
    sent_count = 0
    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        req = conn.execute("SELECT * FROM blood_requests WHERE id = ?", (request_id,)).fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Request not found")
        if req["status"] in ("Bank Reserved", "Donors Found", "Fulfilled", "Closed"):
            raise HTTPException(status_code=409, detail="This request is already covered, fulfilled, or closed")
        conn.execute(
            """UPDATE request_alerts SET status = 'EXPIRED'
               WHERE request_id = ? AND status = 'SENT'
                 AND julianday('now') - julianday(sent_at) > ?""",
            (request_id, settings.donor_alert_ttl_hours / 24.0),
        )
        yes_count = conn.execute(
            "SELECT COUNT(*) FROM request_alerts WHERE request_id = ? AND status = 'YES'",
            (request_id,),
        ).fetchone()[0]
        pending_count = conn.execute(
            "SELECT COUNT(*) FROM request_alerts WHERE request_id = ? AND status = 'SENT'",
            (request_id,),
        ).fetchone()[0]
        remaining_slots = max(0, req["units_required"] - req["units_reserved_from_bank"] - yes_count - pending_count)
        if remaining_slots == 0:
            raise HTTPException(status_code=409, detail="Enough donor responses are already pending or confirmed")

        for donor_id in body.donor_ids:
            if sent_count >= remaining_slots:
                break
            already = conn.execute(
                "SELECT id FROM request_alerts WHERE request_id = ? AND donor_id = ?",
                (request_id, donor_id),
            ).fetchone()
            if already:
                continue
            donor = conn.execute(
                "SELECT id, name, phone_encrypted, phone_masked, available, opted_out, consent_given, medical_cleared, last_donated_at FROM donors WHERE id = ?",
                (donor_id,),
            ).fetchone()
            if not donor or not is_donor_eligible(donor):
                continue
            phone_e164 = decrypt_phone(donor["phone_encrypted"])
            if not phone_e164:
                continue
            msg = (
                f"HemoLink [{req['urgency']}]: {req['blood_group']} ({req['component']}) needed at "
                f"{req['hospital_name']} (PIN {req['pin']}). Reply YES {request_id} if willing, or NO {request_id}."
            )
            gw_res = sms_gateway.send_sms(phone_e164, msg)
            conn.execute(
                """
                INSERT INTO request_alerts (request_id, donor_id, channel, status, external_msg_id, sent_at)
                VALUES (?, ?, 'sms', 'SENT', ?, ?)
                """,
                (request_id, donor_id, gw_res["message_id"], now),
            )
            conn.execute(
                """
                INSERT INTO sms_logs (donor_id, phone_masked, direction, body, request_id, provider_msg_id, created_at)
                VALUES (?, ?, 'outbound', ?, ?, ?, ?)
                """,
                (donor_id, donor["phone_masked"], msg, request_id, gw_res["message_id"], now),
            )
            sent_count += 1

        if sent_count > 0 and req["status"] == "Searching":
            conn.execute(
                "UPDATE blood_requests SET status = 'Notified', updated_at = ? WHERE id = ?",
                (now, request_id),
            )
        write_audit(conn, "user", user["sub"], "NOTIFY_DONORS", "blood_request", request_id, {"sent_count": sent_count})
        return {"request_id": request_id, "sent_count": sent_count}


@router.patch("/{request_id}/status")
def update_request_status(
    request_id: str,
    body: StatusUpdatePayload,
    user=Depends(require_role("admin", "coordinator")),
):
    if body.status not in STATUSES:
        raise HTTPException(status_code=400, detail="Invalid status")
    if body.status not in ("Fulfilled", "Closed"):
        raise HTTPException(status_code=400, detail="This status is managed automatically by the request workflow")
    now = utcnow_iso()
    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT status FROM blood_requests WHERE id = ?", (request_id,)).fetchone()
        if not current:
            raise HTTPException(status_code=404, detail="Request not found")
        if current["status"] in ("Fulfilled", "Closed"):
            raise HTTPException(status_code=409, detail="Fulfilled or closed requests cannot be changed")
        if body.status == "Fulfilled" and current["status"] not in ("Bank Reserved", "Donors Found"):
            raise HTTPException(status_code=409, detail="A request can only be fulfilled after stock reservation or donor confirmation")
        conn.execute(
            "UPDATE blood_requests SET status = ?, updated_at = ? WHERE id = ?",
            (body.status, now, request_id),
        )
        if body.status in ("Fulfilled", "Closed"):
            conn.execute("UPDATE request_alerts SET status = 'EXPIRED' WHERE request_id = ? AND status = 'SENT'", (request_id,))
        write_audit(conn, "user", user["sub"], "UPDATE_REQUEST_STATUS", "blood_request", request_id, {"status": body.status})
        return {"id": request_id, "status": body.status}
