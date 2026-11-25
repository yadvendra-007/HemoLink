import math
import sqlite3
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from ..config import settings

BLOOD_GROUPS = ["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"]

# Recipient group -> list of compatible donor / RBC blood groups
COMPATIBLE_GROUPS: Dict[str, List[str]] = {
    "O-": ["O-"],
    "O+": ["O+", "O-"],
    "A-": ["A-", "O-"],
    "A+": ["A+", "A-", "O+", "O-"],
    "B-": ["B-", "O-"],
    "B+": ["B+", "B-", "O+", "O-"],
    "AB-": ["AB-", "A-", "B-", "O-"],
    "AB+": BLOOD_GROUPS,
}


def haversine_km(
    lat1: Optional[float],
    lon1: Optional[float],
    lat2: Optional[float],
    lon2: Optional[float],
) -> Optional[float]:
    if None in (lat1, lon1, lat2, lon2):
        return None
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


def pin_distance_score(pin1: str, pin2: str) -> int:
    if pin1 == pin2:
        return 0
    # Same 3-digit postal sorting region gets priority over raw numeric subtraction
    same_region = 0 if pin1[:3] == pin2[:3] else 100000
    try:
        return same_region + abs(int(pin1) - int(pin2))
    except ValueError:
        return 999999


def days_since_donation(last_donated_at: Optional[str]) -> Optional[int]:
    if not last_donated_at:
        return None
    try:
        d = datetime.fromisoformat(last_donated_at[:10]).date()
        return (date.today() - d).days
    except ValueError:
        return None


def is_donor_eligible(row: sqlite3.Row) -> bool:
    if not row["available"] or row["opted_out"] or not row["consent_given"] or not row["medical_cleared"]:
        return False
    if row["last_donated_at"]:
        days = days_since_donation(row["last_donated_at"])
        if days is None or days < settings.donor_cooldown_days:
            return False
    return True


def find_matching_blood_banks(
    conn: sqlite3.Connection,
    blood_group: str,
    component: str,
    pin: str,
    include_compatible: bool = False,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
) -> List[Dict[str, Any]]:
    # The generic compatibility table is RBC-specific. Do not apply it to plasma,
    # platelets, or whole blood without a component-specific clinical protocol.
    groups = COMPATIBLE_GROUPS.get(blood_group, [blood_group]) if include_compatible and component == "PRBC" else [blood_group]
    placeholders = ",".join("?" for _ in groups)
    max_age_days = settings.inventory_max_age_hours / 24.0
    rows = conn.execute(
        f"""
        SELECT b.id, b.name, b.license_no, b.city, b.pin, b.lat, b.lon, b.contact_phone,
               b.last_synced_at, i.blood_group, i.component, i.units_available, i.units_reserved
        FROM blood_bank_inventory i
        JOIN blood_banks b ON b.id = i.blood_bank_id
        WHERE b.status = 'active'
          AND b.last_synced_at IS NOT NULL
          AND julianday('now') - julianday(b.last_synced_at) <= ?
          AND i.component = ?
          AND i.blood_group IN ({placeholders})
          AND i.units_available > 0
        """,
        [max_age_days, component, *groups],
    ).fetchall()

    results = []
    for r in rows:
        dist_km = haversine_km(lat, lon, r["lat"], r["lon"])
        results.append(
            {
                "blood_bank_id": r["id"],
                "name": r["name"],
                "license_no": r["license_no"],
                "city": r["city"],
                "pin": r["pin"],
                "contact_phone": r["contact_phone"],
                "blood_group": r["blood_group"],
                "exact_group": r["blood_group"] == blood_group,
                "component": r["component"],
                "units_available": r["units_available"],
                "units_reserved": r["units_reserved"],
                "distance_km": dist_km,
                "pin_score": pin_distance_score(r["pin"], pin),
                "last_synced_at": r["last_synced_at"],
            }
        )

    results.sort(
        key=lambda x: (
            0 if x["exact_group"] else 1,
            x["distance_km"] if x["distance_km"] is not None else 99999.0,
            x["pin_score"],
            -x["units_available"],
        )
    )
    return results


def find_matching_donors(
    conn: sqlite3.Connection,
    blood_group: str,
    pin: str,
    include_compatible: bool = False,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    request_id: Optional[str] = None,
    component: str = "PRBC",
) -> Dict[str, Any]:
    groups = COMPATIBLE_GROUPS.get(blood_group, [blood_group]) if include_compatible and component == "PRBC" else [blood_group]
    placeholders = ",".join("?" for _ in groups)
    rows = conn.execute(
        f"""
        SELECT id, name, blood_group, pin, lat, lon, phone_masked, available,
               opted_out, consent_given, medical_cleared, last_donated_at
        FROM donors
        WHERE blood_group IN ({placeholders})
        """,
        groups,
    ).fetchall()

    alerts_by_donor: Dict[str, str] = {}
    if request_id:
        alert_rows = conn.execute(
            "SELECT donor_id, status FROM request_alerts WHERE request_id = ?",
            (request_id,),
        ).fetchall()
        alerts_by_donor = {a["donor_id"]: a["status"] for a in alert_rows}

    eligible: List[Dict[str, Any]] = []
    excluded_count = 0
    for r in rows:
        if not is_donor_eligible(r):
            excluded_count += 1
            continue
        dist_km = haversine_km(lat, lon, r["lat"], r["lon"])
        eligible.append(
            {
                "id": r["id"],
                "name": r["name"],
                "blood_group": r["blood_group"],
                "exact_group": r["blood_group"] == blood_group,
                "pin": r["pin"],
                "phone_masked": r["phone_masked"],
                "distance_km": dist_km,
                "pin_score": pin_distance_score(r["pin"], pin),
                "alert_status": alerts_by_donor.get(r["id"]),
            }
        )

    eligible.sort(
        key=lambda x: (
            0 if x["exact_group"] else 1,
            x["distance_km"] if x["distance_km"] is not None else 99999.0,
            x["pin_score"],
        )
    )
    return {"donors": eligible, "excluded_count": excluded_count}
