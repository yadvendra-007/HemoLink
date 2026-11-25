import json
import re
import secrets
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from ..db import db_session, utcnow_iso, write_audit
from ..security import decrypt_secret, encrypt_secret, hash_api_key, require_role, verify_webhook_signature
from ..services.matching import BLOOD_GROUPS

router = APIRouter(prefix="/api/v1/blood-banks", tags=["blood-banks"])
COMPONENTS = {"WB", "PRBC", "FFP", "PLT"}


class BloodBankCreate(BaseModel):
    name: str = Field(..., min_length=3, max_length=160)
    license_no: str = Field(..., min_length=3, max_length=80)
    city: str = Field(..., min_length=2, max_length=100)
    pin: str = Field(..., pattern=r"^\d{6}$")
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lon: Optional[float] = Field(None, ge=-180, le=180)
    contact_phone: str = Field("", max_length=20)
    webhook_url: str = Field("", max_length=500)


class InventoryItem(BaseModel):
    blood_group: str
    component: str = "PRBC"
    units_available: int = Field(..., ge=0, le=10000)
    units_reserved: int = Field(0, ge=0, le=10000)


class InventoryBulkUpdate(BaseModel):
    items: List[InventoryItem] = Field(..., min_length=1, max_length=100)


class ReserveStockRequest(BaseModel):
    request_id: str
    blood_group: str
    component: str = "PRBC"
    units: int = Field(..., ge=1, le=20)


@router.get("")
def list_blood_banks(user=Depends(require_role("admin", "blood_bank", "coordinator"))):
    with db_session() as conn:
        if user["role"] == "blood_bank":
            if not user.get("blood_bank_id"):
                raise HTTPException(status_code=403, detail="Blood bank account is not linked to a bank")
            banks = conn.execute(
                """SELECT id, name, license_no, city, pin, lat, lon, contact_phone, webhook_url, status, last_synced_at
                   FROM blood_banks WHERE id = ? ORDER BY name""",
                (user["blood_bank_id"],),
            ).fetchall()
        else:
            banks = conn.execute(
                """SELECT id, name, license_no, city, pin, lat, lon, contact_phone, webhook_url, status, last_synced_at
                   FROM blood_banks ORDER BY name"""
            ).fetchall()
        bank_ids = [b["id"] for b in banks]
        if not bank_ids:
            inv_rows = []
        else:
            placeholders = ",".join("?" for _ in bank_ids)
            inv_rows = conn.execute(
                f"SELECT blood_bank_id, blood_group, component, units_available, units_reserved, updated_at FROM blood_bank_inventory WHERE blood_bank_id IN ({placeholders})",
                bank_ids,
            ).fetchall()
        inv_map = {}
        for i in inv_rows:
            inv_map.setdefault(i["blood_bank_id"], []).append(dict(i))
        return {
            "blood_banks": [
                {**dict(b), "inventory": inv_map.get(b["id"], [])} for b in banks
            ]
        }


@router.post("", status_code=201)
def register_blood_bank(
    body: BloodBankCreate,
    user=Depends(require_role("admin")),
):
    if (body.lat is None) != (body.lon is None):
        raise HTTPException(status_code=400, detail="Latitude and longitude must be supplied together")
    bank_id = f"BB-{uuid.uuid4().hex[:6].upper()}"
    raw_api_key = f"hlk_{secrets.token_urlsafe(24)}"
    raw_webhook_secret = secrets.token_urlsafe(32)
    now = utcnow_iso()
    with db_session() as conn:
        if conn.execute("SELECT id FROM blood_banks WHERE license_no = ?", (body.license_no,)).fetchone():
            raise HTTPException(status_code=409, detail="Blood bank with this license number already exists")
        conn.execute(
            """
            INSERT INTO blood_banks
            (id, name, license_no, city, pin, lat, lon, contact_phone, webhook_url, api_key_hash, webhook_secret_encrypted, status, last_synced_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                bank_id,
                body.name.strip(),
                body.license_no.strip(),
                body.city.strip(),
                body.pin.strip(),
                body.lat,
                body.lon,
                body.contact_phone.strip(),
                body.webhook_url.strip(),
                hash_api_key(raw_api_key),
                encrypt_secret(raw_webhook_secret),
                now,
                now,
            ),
        )
        write_audit(conn, "user", user["sub"], "REGISTER_BLOOD_BANK", "blood_bank", bank_id, {"license_no": body.license_no})
        return {
            "id": bank_id,
            "api_key": raw_api_key,
            "webhook_secret": raw_webhook_secret,
            "note": "Store both credentials securely; they will not be shown again.",
        }




@router.post("/{bank_id}/rotate-credentials")
def rotate_blood_bank_credentials(
    bank_id: str,
    user=Depends(require_role("admin")),
):
    api_key = f"hlk_{secrets.token_urlsafe(24)}"
    webhook_secret = secrets.token_urlsafe(32)
    with db_session() as conn:
        bank = conn.execute("SELECT id FROM blood_banks WHERE id = ?", (bank_id,)).fetchone()
        if not bank:
            raise HTTPException(status_code=404, detail="Blood bank not found")
        conn.execute(
            "UPDATE blood_banks SET api_key_hash = ?, webhook_secret_encrypted = ? WHERE id = ?",
            (hash_api_key(api_key), encrypt_secret(webhook_secret), bank_id),
        )
        write_audit(conn, "user", user["sub"], "ROTATE_BLOOD_BANK_CREDENTIALS", "blood_bank", bank_id, {})
        return {"id": bank_id, "api_key": api_key, "webhook_secret": webhook_secret, "note": "Store both credentials securely; previous credentials are now invalid."}


@router.put("/{bank_id}/inventory")
def update_inventory(
    bank_id: str,
    body: InventoryBulkUpdate,
    user=Depends(require_role("admin", "blood_bank")),
):
    if user["role"] == "blood_bank" and user.get("blood_bank_id") != bank_id:
        raise HTTPException(status_code=403, detail="Cannot update another blood bank's inventory")
    keys = [(item.blood_group.upper().strip(), item.component.upper().strip()) for item in body.items]
    if len(keys) != len(set(keys)):
        raise HTTPException(status_code=400, detail="Duplicate blood group/component entries are not allowed")
    now = utcnow_iso()
    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT id FROM blood_banks WHERE id = ?", (bank_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Blood bank not found")
        for item in body.items:
            bg = item.blood_group.upper().strip()
            comp = item.component.upper().strip()
            if bg not in BLOOD_GROUPS or comp not in COMPONENTS:
                raise HTTPException(status_code=400, detail=f"Invalid group/component: {bg}/{comp}")
            conn.execute(
                """
                INSERT INTO blood_bank_inventory (blood_bank_id, blood_group, component, units_available, units_reserved, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(blood_bank_id, blood_group, component)
                DO UPDATE SET units_available = excluded.units_available,
                              units_reserved = excluded.units_reserved,
                              updated_at = excluded.updated_at
                """,
                (bank_id, bg, comp, item.units_available, item.units_reserved, now),
            )
        conn.execute("UPDATE blood_banks SET last_synced_at = ? WHERE id = ?", (now, bank_id))
        write_audit(conn, "user", user["sub"], "UPDATE_INVENTORY", "blood_bank", bank_id, {"count": len(body.items)})
        return {"blood_bank_id": bank_id, "updated_items": len(body.items), "synced_at": now}


@router.post("/webhook/inventory")
async def blood_bank_webhook_sync(
    request: Request,
    x_api_key: Optional[str] = Header(None),
    x_hemolink_signature: Optional[str] = Header(None),
    x_hemolink_timestamp: Optional[str] = Header(None),
    x_hemolink_event_id: Optional[str] = Header(None),
):
    """Machine-to-machine endpoint for external Blood Bank / e-RaktKosh ERP inventory sync."""
    raw_body = await request.body()
    if len(raw_body) > 256_000:
        raise HTTPException(status_code=413, detail="Inventory payload exceeds 256 KB")
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header")
    with db_session() as conn:
        bank = conn.execute(
            "SELECT id, webhook_secret_encrypted FROM blood_banks WHERE api_key_hash = ? AND status = 'active'",
            (hash_api_key(x_api_key),),
        ).fetchone()
    if not bank:
        raise HTTPException(status_code=401, detail="Invalid or suspended blood bank API key")
    bank_secret = decrypt_secret(bank["webhook_secret_encrypted"] or "")
    if not bank_secret:
        raise HTTPException(status_code=401, detail="Blood bank webhook credentials require rotation")
    if not x_hemolink_event_id or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", x_hemolink_event_id):
        raise HTTPException(status_code=400, detail="Missing or invalid X-HemoLink-Event-ID")
    if not verify_webhook_signature(raw_body, x_hemolink_signature or "", bank_secret, x_hemolink_timestamp or "", x_hemolink_event_id):
        raise HTTPException(status_code=401, detail="Invalid X-HemoLink-Signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list) or not payload["items"] or len(payload["items"]) > 100:
            raise ValueError("items must be a non-empty array with at most 100 entries")
        items = [InventoryItem(**i) for i in payload["items"]]
        keys = [(item.blood_group.upper().strip(), item.component.upper().strip()) for item in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate blood group/component entries are not allowed")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid inventory webhook payload") from exc
    now = utcnow_iso()

    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        bank_id = bank["id"]
        conn.execute("DELETE FROM webhook_events WHERE julianday('now') - julianday(received_at) > 30")
        inserted = conn.execute(
            "INSERT OR IGNORE INTO webhook_events (event_id, blood_bank_id, received_at) VALUES (?, ?, ?)",
            (x_hemolink_event_id, bank_id, now),
        )
        if inserted.rowcount != 1:
            raise HTTPException(status_code=409, detail="Duplicate webhook event; this event has already been processed")
        for item in items:
            bg = item.blood_group.upper().strip()
            comp = item.component.upper().strip()
            if bg not in BLOOD_GROUPS or comp not in COMPONENTS:
                raise HTTPException(status_code=400, detail=f"Invalid group/component: {bg}/{comp}")
            conn.execute(
                """
                INSERT INTO blood_bank_inventory (blood_bank_id, blood_group, component, units_available, units_reserved, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(blood_bank_id, blood_group, component)
                DO UPDATE SET units_available = excluded.units_available,
                              units_reserved = excluded.units_reserved,
                              updated_at = excluded.updated_at
                """,
                (bank_id, bg, comp, item.units_available, item.units_reserved, now),
            )
        conn.execute("UPDATE blood_banks SET last_synced_at = ? WHERE id = ?", (now, bank_id))
        write_audit(conn, "blood_bank_api", bank_id, "WEBHOOK_INVENTORY_SYNC", "blood_bank", bank_id, {"count": len(items)})
        return {"status": "synced", "blood_bank_id": bank_id, "items": len(items), "synced_at": now}



@router.get("/{bank_id}/donor-candidates")
def list_donor_candidates(
    bank_id: str,
    user=Depends(require_role("admin", "blood_bank", "coordinator")),
):
    if user["role"] == "blood_bank" and user.get("blood_bank_id") != bank_id:
        raise HTTPException(status_code=403, detail="Cannot view candidates for another blood bank")
    with db_session() as conn:
        bank = conn.execute("SELECT id FROM blood_banks WHERE id = ?", (bank_id,)).fetchone()
        if not bank:
            raise HTTPException(status_code=404, detail="Blood bank not found")
        rows = conn.execute(
            """
            SELECT DISTINCT d.id, d.name, d.blood_group, d.pin, d.phone_masked,
                   d.consent_given, d.medical_cleared, d.last_donated_at,
                   a.status AS response_status, a.responded_at, r.id AS request_id
            FROM donors d
            JOIN request_alerts a ON a.donor_id = d.id AND a.status = 'YES'
            JOIN blood_requests r ON r.id = a.request_id
            WHERE r.blood_bank_id = ? AND r.status IN ('Searching', 'Notified', 'Donors Found')
            ORDER BY a.responded_at DESC
            """,
            (bank_id,),
        ).fetchall()
        return {"blood_bank_id": bank_id, "candidates": [dict(row) for row in rows]}

@router.post("/{bank_id}/reserve")
def reserve_stock_for_request(
    bank_id: str,
    body: ReserveStockRequest,
    user=Depends(require_role("admin", "blood_bank", "coordinator")),
):
    now = utcnow_iso()
    with db_session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if user["role"] == "blood_bank" and user.get("blood_bank_id") != bank_id:
            raise HTTPException(status_code=403, detail="Cannot reserve stock from another blood bank")
        bg = body.blood_group.upper().strip()
        comp = body.component.upper().strip()
        if bg not in BLOOD_GROUPS or comp not in COMPONENTS:
            raise HTTPException(status_code=400, detail="Invalid blood group or component")
        req = conn.execute(
            "SELECT id, blood_group, component, units_required, units_reserved_from_bank, status FROM blood_requests WHERE id = ?",
            (body.request_id,),
        ).fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Blood request not found")
        if req["status"] in ("Fulfilled", "Closed"):
            raise HTTPException(status_code=409, detail="Cannot reserve stock for a closed or fulfilled request")
        if req["blood_group"] != bg or req["component"] != comp:
            raise HTTPException(status_code=409, detail="Reserved stock must match the request blood group and component")
        assigned_bank = conn.execute("SELECT blood_bank_id FROM blood_requests WHERE id = ?", (body.request_id,)).fetchone()["blood_bank_id"]
        if user["role"] == "blood_bank" and assigned_bank != bank_id:
            raise HTTPException(status_code=403, detail="This request is not assigned to your blood bank")
        if assigned_bank and assigned_bank != bank_id:
            raise HTTPException(status_code=409, detail="This request is assigned to a different blood bank")
        if req["units_reserved_from_bank"] > 0 and assigned_bank != bank_id:
            raise HTTPException(status_code=409, detail="A partially reserved request cannot be split across blood banks in this release")
        if req["units_reserved_from_bank"] + body.units > req["units_required"]:
            raise HTTPException(status_code=409, detail="Reservation exceeds the outstanding request quantity")
        inv = conn.execute(
            """
            SELECT units_available, units_reserved FROM blood_bank_inventory
            WHERE blood_bank_id = ? AND blood_group = ? AND component = ?
            """,
            (bank_id, body.blood_group.upper(), body.component.upper()),
        ).fetchone()
        if not inv or inv["units_available"] < body.units:
            raise HTTPException(status_code=409, detail="Insufficient available units in blood bank inventory")
        stock_update = conn.execute(
            """
            UPDATE blood_bank_inventory
            SET units_available = units_available - ?,
                units_reserved = units_reserved + ?,
                updated_at = ?
            WHERE blood_bank_id = ? AND blood_group = ? AND component = ?
              AND units_available >= ?
            """,
            (body.units, body.units, now, bank_id, bg, comp, body.units),
        )
        if stock_update.rowcount != 1:
            raise HTTPException(status_code=409, detail="Stock changed or insufficient available units; refresh inventory")
        new_reserved = req["units_reserved_from_bank"] + body.units
        donor_yes = conn.execute(
            "SELECT COUNT(*) FROM request_alerts WHERE request_id = ? AND status = 'YES'",
            (body.request_id,),
        ).fetchone()[0]
        if new_reserved >= req["units_required"]:
            new_status = "Bank Reserved"
        elif donor_yes + new_reserved >= req["units_required"]:
            new_status = "Donors Found"
        else:
            new_status = "Searching"
        conn.execute(
            """
            UPDATE blood_requests
            SET units_reserved_from_bank = ?, blood_bank_id = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_reserved, bank_id, new_status, now, body.request_id),
        )
        if new_status in ("Bank Reserved", "Donors Found"):
            conn.execute("UPDATE request_alerts SET status = 'EXPIRED' WHERE request_id = ? AND status = 'SENT'", (body.request_id,))
        write_audit(
            conn,
            "user",
            user["sub"],
            "RESERVE_BANK_STOCK",
            "blood_request",
            body.request_id,
            {"blood_bank_id": bank_id, "units": body.units, "blood_group": body.blood_group},
        )
        return {"request_id": body.request_id, "blood_bank_id": bank_id, "units_reserved": new_reserved, "status": new_status}
