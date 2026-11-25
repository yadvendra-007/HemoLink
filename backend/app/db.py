import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Generator, Optional

from .config import settings


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(settings.db_path)), exist_ok=True)
    conn = sqlite3.connect(settings.db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


@contextmanager
def db_session() -> Generator[sqlite3.Connection, None, None]:
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','blood_bank','coordinator')),
    blood_bank_id TEXT,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blood_banks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    license_no TEXT UNIQUE NOT NULL,
    city TEXT NOT NULL,
    pin TEXT NOT NULL,
    lat REAL,
    lon REAL,
    contact_phone TEXT,
    webhook_url TEXT,
    api_key_hash TEXT NOT NULL,
    webhook_secret_encrypted TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended')),
    last_synced_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blood_bank_inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    blood_bank_id TEXT NOT NULL REFERENCES blood_banks(id) ON DELETE CASCADE,
    blood_group TEXT NOT NULL,
    component TEXT NOT NULL DEFAULT 'PRBC' CHECK(component IN ('WB','PRBC','FFP','PLT')),
    units_available INTEGER NOT NULL DEFAULT 0,
    units_reserved INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(blood_bank_id, blood_group, component)
);

CREATE TABLE IF NOT EXISTS donors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    blood_group TEXT NOT NULL,
    pin TEXT NOT NULL,
    lat REAL,
    lon REAL,
    phone_encrypted TEXT NOT NULL,
    phone_hash TEXT UNIQUE NOT NULL,
    phone_masked TEXT NOT NULL,
    registered_at_bank_id TEXT REFERENCES blood_banks(id),
    available INTEGER NOT NULL DEFAULT 1,
    opted_out INTEGER NOT NULL DEFAULT 0,
    consent_given INTEGER NOT NULL DEFAULT 0,
    consent_at TEXT,
    medical_cleared INTEGER NOT NULL DEFAULT 0,
    last_donated_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blood_requests (
    id TEXT PRIMARY KEY,
    hospital_name TEXT NOT NULL,
    blood_bank_id TEXT REFERENCES blood_banks(id),
    blood_group TEXT NOT NULL,
    component TEXT NOT NULL DEFAULT 'PRBC' CHECK(component IN ('WB','PRBC','FFP','PLT')),
    units_required INTEGER NOT NULL,
    units_reserved_from_bank INTEGER NOT NULL DEFAULT 0,
    location TEXT NOT NULL,
    pin TEXT NOT NULL,
    lat REAL,
    lon REAL,
    urgency TEXT NOT NULL CHECK(urgency IN ('Critical','High','Normal')),
    status TEXT NOT NULL CHECK(status IN ('Searching','Notified','Bank Reserved','Donors Found','Fulfilled','Closed')),
    clinical_notes TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS request_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL REFERENCES blood_requests(id) ON DELETE CASCADE,
    donor_id TEXT NOT NULL REFERENCES donors(id) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'sms',
    status TEXT NOT NULL DEFAULT 'SENT' CHECK(status IN ('SENT','YES','NO','EXPIRED')),
    external_msg_id TEXT,
    sent_at TEXT NOT NULL,
    responded_at TEXT,
    UNIQUE(request_id, donor_id)
);

CREATE TABLE IF NOT EXISTS sms_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_id TEXT REFERENCES donors(id) ON DELETE SET NULL,
    phone_masked TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('outbound','inbound')),
    body TEXT NOT NULL,
    request_id TEXT,
    provider_msg_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    blood_bank_id TEXT NOT NULL REFERENCES blood_banks(id) ON DELETE CASCADE,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    details_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_donors_group_pin ON donors(blood_group, pin);
CREATE INDEX IF NOT EXISTS idx_inventory_group ON blood_bank_inventory(blood_group, component);
CREATE INDEX IF NOT EXISTS idx_alerts_donor ON request_alerts(donor_id, status);
"""


def write_audit(
    conn: sqlite3.Connection,
    actor_type: str,
    actor_id: str,
    action: str,
    entity_type: str,
    entity_id: str,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (actor_type, actor_id, action, entity_type, entity_id, details_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            actor_type,
            actor_id,
            action,
            entity_type,
            entity_id,
            json.dumps(details or {}),
            utcnow_iso(),
        ),
    )


def init_db() -> None:
    with db_session() as conn:
        conn.executescript(SCHEMA_SQL)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(blood_banks)").fetchall()}
        if "webhook_secret_encrypted" not in columns:
            conn.execute("ALTER TABLE blood_banks ADD COLUMN webhook_secret_encrypted TEXT")
        donor_columns = {row["name"] for row in conn.execute("PRAGMA table_info(donors)").fetchall()}
        if "registered_at_bank_id" not in donor_columns:
            conn.execute("ALTER TABLE donors ADD COLUMN registered_at_bank_id TEXT REFERENCES blood_banks(id)")
            # Legacy prototype records used implicit consent and medical clearance defaults.
            # Require explicit re-consent and fresh institutional clearance after upgrade.
            conn.execute("UPDATE donors SET consent_given = 0, available = 0, medical_cleared = 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_donors_registered_bank ON donors(registered_at_bank_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_bank_status ON blood_requests(blood_bank_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_webhook_events_received ON webhook_events(received_at)")