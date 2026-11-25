"""Re-encrypt donor phone numbers and re-key donor phone hashes.

Run only with the application stopped and a verified backup available.
Required environment variables:
  HEMOLINK_DB_PATH
  OLD_HEMOLINK_ENCRYPTION_KEY
  NEW_HEMOLINK_ENCRYPTION_KEY
  NEW_HEMOLINK_SECRET_KEY
"""
import hashlib
import hmac
import os
import sqlite3
import sys

from cryptography.fernet import Fernet, InvalidToken


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    if phone.startswith("+") and len(digits) >= 10:
        return "+" + digits
    return digits


def required(name: str) -> str:
    value = os.getenv(name, "")
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


def main() -> None:
    db_path = required("HEMOLINK_DB_PATH")
    old_fernet = Fernet(required("OLD_HEMOLINK_ENCRYPTION_KEY").encode())
    new_fernet = Fernet(required("NEW_HEMOLINK_ENCRYPTION_KEY").encode())
    new_secret = required("NEW_HEMOLINK_SECRET_KEY").encode()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        donors = conn.execute("SELECT id, phone_encrypted FROM donors").fetchall()
        for donor in donors:
            try:
                phone = old_fernet.decrypt(donor["phone_encrypted"].encode()).decode()
            except InvalidToken as exc:
                raise RuntimeError(f"Could not decrypt donor {donor['id']}; aborting without committing") from exc
            normalized = normalize_phone(phone)
            new_hash = hmac.new(new_secret, normalized.encode(), hashlib.sha256).hexdigest()
            new_ciphertext = new_fernet.encrypt(normalized.encode()).decode()
            conn.execute(
                "UPDATE donors SET phone_encrypted = ?, phone_hash = ? WHERE id = ?",
                (new_ciphertext, new_hash, donor["id"]),
            )

        # If an earlier intermediate build stored encrypted per-bank webhook secrets,
        # re-encrypt them too. The original uploaded build used a shared secret instead.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(blood_banks)")}
        if "webhook_secret_encrypted" in columns:
            banks = conn.execute(
                "SELECT id, webhook_secret_encrypted FROM blood_banks WHERE webhook_secret_encrypted IS NOT NULL"
            ).fetchall()
            for bank in banks:
                secret = old_fernet.decrypt(bank["webhook_secret_encrypted"].encode()).decode()
                conn.execute(
                    "UPDATE blood_banks SET webhook_secret_encrypted = ? WHERE id = ?",
                    (new_fernet.encrypt(secret.encode()).decode(), bank["id"]),
                )

        conn.commit()
        print(f"Re-keyed {len(donors)} donor phone records. User sessions are invalidated; rotate every blood-bank integration credential.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
