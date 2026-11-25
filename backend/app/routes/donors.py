import re
import uuid
from typing import Optional
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..db import db_session, utcnow_iso, write_audit
from ..security import encrypt_phone, hash_phone, mask_phone, require_role
from ..services.matching import BLOOD_GROUPS, days_since_donation, is_donor_eligible

router = APIRouter(prefix="/api/v1/donors", tags=["donors"])


class DonorCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    blood_group: str
    pin: str = Field(..., pattern=r"^\d{6}$")
    phone: str = Field(..., min_length=10, max_length=20, pattern=r"^\+?[0-9 ()-]+$")
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lon: Optional[float] = Field(None, ge=-180, le=180)
    last_donated_at: Optional[date] = None
    consent_given: bool = False
    blood_bank_id: Optional[str] = None


class DonorAvailabilityUpdate(BaseModel):
    available: bool


class DonorBankAssignment(BaseModel):
    blood_bank_id: str


class RecordDonationRequest(BaseModel):
    donated_at: Optional[str] = None


@router.get("")
def list_donors(
    q: str = Query("", description="Search by name, ID, blood group, or PIN"),
    user=Depends(require_role("admin", "blood_bank", "coordinator")),
):
    with db_session() as conn:
        if user["role"] == "blood_bank":
            rows = conn.execute(
                """SELECT id, name, blood_group, pin, lat, lon, phone_masked, registered_at_bank_id, available,
                          opted_out, consent_given, medical_cleared, last_donated_at, created_at
                   FROM donors WHERE registered_at_bank_id = ? ORDER BY created_at DESC""",
                (user.get("blood_bank_id"),),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id, name, blood_group, pin, lat, lon, phone_masked, registered_at_bank_id, available,
                          opted_out, consent_given, medical_cleared, last_donated_at, created_at
                   FROM donors ORDER BY created_at DESC"""
            ).fetchall()
        needle = q.strip().lower()
        items = []
        for r in rows:
            if needle and needle not in f"{r['id']} {r['name']} {r['blood_group']} {r['pin']}".lower():
                continue
            days = days_since_donation(r["last_donated_at"])
            items.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "blood_group": r["blood_group"],
                    "pin": r["pin"],
                    "phone_masked": r["phone_masked"],
                    "registered_at_bank_id": r["registered_at_bank_id"],
                    "available": bool(r["available"]),
                    "opted_out": bool(r["opted_out"]),
                    "consent_given": bool(r["consent_given"]),
                    "medical_cleared": bool(r["medical_cleared"]),
                    "last_donated_at": r["last_donated_at"],
                    "days_since_donation": days,
                    "eligible": is_donor_eligible(r),
                }
            )
        return {"donors": items}


@router.post("", status_code=201)
def create_donor(
    body: DonorCreate,
    user=Depends(require_role("admin", "blood_bank", "coordinator")),
):
    bg = body.blood_group.upper().strip()
    if bg not in BLOOD_GROUPS:
        raise HTTPException(status_code=400, detail="Invalid blood group")
    if (body.lat is None) != (body.lon is None):
        raise HTTPException(status_code=400, detail="Latitude and longitude must be supplied together")
    if not re.fullmatch(r"\d{6}", body.pin.strip()):
        raise HTTPException(status_code=400, detail="PIN must be 6 digits")
    digits = "".join(c for c in body.phone if c.isdigit())
    if len(digits) < 10:
        raise HTTPException(status_code=400, detail="Phone must contain at least 10 digits")
    if not body.consent_given:
        raise HTTPException(status_code=400, detail="Informed donor consent is required")

    p_hash = hash_phone(body.phone)
    donor_id = f"D-{uuid.uuid4().hex[:6].upper()}"
    now = utcnow_iso()
    if body.last_donated_at and body.last_donated_at > date.today():
        raise HTTPException(status_code=400, detail="Last donation date cannot be in the future")

    with db_session() as conn:
        bank_id = user.get("blood_bank_id") if user["role"] == "blood_bank" else body.blood_bank_id
        if user["role"] == "blood_bank" and not bank_id:
            raise HTTPException(status_code=403, detail="Blood bank account is not linked to a bank")
        if bank_id and not conn.execute("SELECT id FROM blood_banks WHERE id = ? AND status = 'active'", (bank_id,)).fetchone():
            raise HTTPException(status_code=400, detail="Selected blood bank does not exist or is inactive")
        if conn.execute("SELECT id FROM donors WHERE phone_hash = ?", (p_hash,)).fetchone():
            raise HTTPException(status_code=409, detail="A donor with this phone number is already registered")
        conn.execute(
            """
            INSERT INTO donors
            (id, name, blood_group, pin, lat, lon, phone_encrypted, phone_hash, phone_masked,
             registered_at_bank_id, available, consent_given, consent_at, medical_cleared, last_donated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?)
            """,
            (
                donor_id,
                body.name.strip(),
                bg,
                body.pin.strip(),
                body.lat,
                body.lon,
                encrypt_phone(body.phone),
                p_hash,
                mask_phone(body.phone),
                bank_id,
                now,
                0,
                body.last_donated_at.isoformat() if body.last_donated_at else None,
                now,
            ),
        )
        write_audit(conn, "user", user["sub"], "CREATE_DONOR", "donor", donor_id, {"blood_group": bg, "pin": body.pin})
        return {"id": donor_id, "phone_masked": mask_phone(body.phone)}



@router.patch("/{donor_id}/bank")
def assign_donor_to_bank(
    donor_id: str,
    body: DonorBankAssignment,
    user=Depends(require_role("admin", "coordinator")),
):
    with db_session() as conn:
        donor = conn.execute("SELECT id FROM donors WHERE id = ?", (donor_id,)).fetchone()
        if not donor:
            raise HTTPException(status_code=404, detail="Donor not found")
        bank = conn.execute("SELECT id FROM blood_banks WHERE id = ? AND status = 'active'", (body.blood_bank_id,)).fetchone()
        if not bank:
            raise HTTPException(status_code=404, detail="Active blood bank not found")
        conn.execute("UPDATE donors SET registered_at_bank_id = ? WHERE id = ?", (body.blood_bank_id, donor_id))
        write_audit(conn, "user", user["sub"], "ASSIGN_DONOR_TO_BANK", "donor", donor_id, {"blood_bank_id": body.blood_bank_id})
        return {"donor_id": donor_id, "blood_bank_id": body.blood_bank_id}

@router.patch("/{donor_id}/availability")
def update_availability(
    donor_id: str,
    body: DonorAvailabilityUpdate,
    user=Depends(require_role("admin", "blood_bank", "coordinator")),
):
    with db_session() as conn:
        row = conn.execute("SELECT id, consent_given, opted_out, registered_at_bank_id FROM donors WHERE id = ?", (donor_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Donor not found")
        if user["role"] == "blood_bank" and row["registered_at_bank_id"] != user.get("blood_bank_id"):
            raise HTTPException(status_code=403, detail="Cannot update a donor registered at another institution")
        if body.available and (not row["consent_given"] or row["opted_out"]):
            raise HTTPException(status_code=409, detail="Donor must provide consent and opt back in before becoming available")
        conn.execute("UPDATE donors SET available = ? WHERE id = ?", (1 if body.available else 0, donor_id))
        if not body.available:
            conn.execute("UPDATE request_alerts SET status = 'EXPIRED' WHERE donor_id = ? AND status = 'SENT'", (donor_id,))
        write_audit(conn, "user", user["sub"], "TOGGLE_AVAILABILITY", "donor", donor_id, {"available": body.available})
        return {"id": donor_id, "available": body.available}


@router.post("/{donor_id}/record-donation")
def record_donation(
    donor_id: str,
    body: RecordDonationRequest,
    user=Depends(require_role("admin", "blood_bank")),
):
    donated_at = body.donated_at.isoformat() if body.donated_at else utcnow_iso()[:10]
    if date.fromisoformat(donated_at) > date.today():
        raise HTTPException(status_code=400, detail="Donation date cannot be in the future")
    with db_session() as conn:
        row = conn.execute("SELECT id, medical_cleared, consent_given, registered_at_bank_id FROM donors WHERE id = ?", (donor_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Donor not found")
        if not row["medical_cleared"] or not row["consent_given"]:
            raise HTTPException(status_code=409, detail="Donor must have active consent and verified medical clearance before recording a donation")
        if user["role"] == "blood_bank":
            if row["registered_at_bank_id"] != user.get("blood_bank_id"):
                raise HTTPException(status_code=403, detail="Cannot record a donation for a donor registered at another institution")
            candidate = conn.execute(
                """SELECT 1 FROM request_alerts a JOIN blood_requests r ON r.id = a.request_id
                   WHERE a.donor_id = ? AND a.status = 'YES' AND r.blood_bank_id = ? AND r.status IN ('Searching', 'Notified', 'Donors Found') LIMIT 1""",
                (donor_id, user.get("blood_bank_id")),
            ).fetchone()
            if not candidate:
                raise HTTPException(status_code=403, detail="Donor is not a confirmed candidate for your blood bank")
        conn.execute("UPDATE donors SET last_donated_at = ?, available = 0 WHERE id = ?", (donated_at, donor_id))
        conn.execute("UPDATE request_alerts SET status = 'EXPIRED' WHERE donor_id = ? AND status = 'SENT'", (donor_id,))
        write_audit(conn, "user", user["sub"], "RECORD_DONATION", "donor", donor_id, {"donated_at": donated_at})
        return {"id": donor_id, "last_donated_at": donated_at}



@router.patch("/{donor_id}/medical-clearance")
def update_medical_clearance(
    donor_id: str,
    body: dict,
    user=Depends(require_role("admin", "blood_bank")),
):
    cleared = body.get("medical_cleared")
    if not isinstance(cleared, bool):
        raise HTTPException(status_code=422, detail="medical_cleared must be a boolean")
    with db_session() as conn:
        row = conn.execute("SELECT id FROM donors WHERE id = ?", (donor_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Donor not found")
        if user["role"] == "blood_bank":
            donor_bank = conn.execute("SELECT registered_at_bank_id FROM donors WHERE id = ?", (donor_id,)).fetchone()
            if donor_bank["registered_at_bank_id"] != user.get("blood_bank_id"):
                raise HTTPException(status_code=403, detail="Cannot clear a donor registered at another institution")
        conn.execute("UPDATE donors SET medical_cleared = ? WHERE id = ?", (1 if cleared else 0, donor_id))
        write_audit(conn, "user", user["sub"], "UPDATE_MEDICAL_CLEARANCE", "donor", donor_id, {"medical_cleared": cleared})
        return {"id": donor_id, "medical_cleared": cleared}

@router.delete("/{donor_id}")
def delete_donor(
    donor_id: str,
    user=Depends(require_role("admin")),
):
    with db_session() as conn:
        res = conn.execute("DELETE FROM donors WHERE id = ?", (donor_id,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Donor not found")
        write_audit(conn, "user", user["sub"], "DELETE_DONOR", "donor", donor_id, {})
        return {"deleted": donor_id}
