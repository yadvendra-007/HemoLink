import hashlib
import hmac
import time

from backend.app.security import (
    hash_password,
    needs_password_rehash,
    verify_password,
    verify_webhook_signature,
)


def test_new_and_legacy_password_hashes_are_supported():
    password = "A-strong-password-2026!"
    current = hash_password(password)
    assert verify_password(password, current)
    assert not verify_password("wrong", current)
    assert not needs_password_rehash(current)

    legacy_salt = "0123456789abcdef0123456789abcdef"
    legacy_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), legacy_salt.encode(), 120_000
    ).hex()
    legacy = f"{legacy_salt}${legacy_hash}"
    assert verify_password(password, legacy)
    assert needs_password_rehash(legacy)


def test_webhook_signature_binds_timestamp_event_and_body():
    secret = "per-bank-secret"
    timestamp = str(int(time.time()))
    event_id = "event-12345678"
    body = b'{"items":[{"blood_group":"O+","component":"PRBC","units_available":2}]}'
    signed = timestamp.encode() + b"." + event_id.encode() + b"." + body
    signature = "sha256=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()

    assert verify_webhook_signature(body, signature, secret, timestamp, event_id)
    assert not verify_webhook_signature(body, signature, secret, timestamp, "event-other-123")
    assert not verify_webhook_signature(body + b" ", signature, secret, timestamp, event_id)
    assert not verify_webhook_signature(body, signature, secret, str(int(time.time()) - 600), event_id)


def test_non_prbc_matching_does_not_apply_rbc_compatibility():
    import sqlite3

    from backend.app.db import utcnow_iso
    from backend.app.services.matching import find_matching_blood_banks

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE blood_banks (
            id TEXT, name TEXT, license_no TEXT, city TEXT, pin TEXT,
            lat REAL, lon REAL, contact_phone TEXT, last_synced_at TEXT, status TEXT
        );
        CREATE TABLE blood_bank_inventory (
            blood_bank_id TEXT, blood_group TEXT, component TEXT,
            units_available INTEGER, units_reserved INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO blood_banks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BB-TEST", "Test Bank", "LIC-1", "Bhopal", "462001", None, None, "", utcnow_iso(), "active"),
    )
    conn.execute(
        "INSERT INTO blood_bank_inventory VALUES (?, ?, ?, ?, ?)",
        ("BB-TEST", "O+", "FFP", 3, 0),
    )
    assert find_matching_blood_banks(conn, "A+", "FFP", "462001", True) == []
