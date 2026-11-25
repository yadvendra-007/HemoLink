import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, Header, HTTPException, status

from .config import settings

_fernet = Fernet(settings.encryption_key.encode())


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    if phone.startswith("+") and len(digits) >= 10:
        return "+" + digits
    return digits


def mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) >= 10:
        tail = digits[-10:]
        return f"{tail[:2]}XXXXXX{tail[8:]}"
    return "XXXXXXXXXX"


def encrypt_phone(phone: str) -> str:
    norm = normalize_phone(phone)
    return _fernet.encrypt(norm.encode()).decode()


def decrypt_phone(token: str) -> str:
    try:
        return _fernet.decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


def encrypt_secret(value: str) -> str:
    return _fernet.encrypt(value.encode()).decode()


def decrypt_secret(token: str) -> str:
    try:
        return _fernet.decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


def hash_phone(phone: str) -> str:
    norm = normalize_phone(phone)
    return hmac.new(
        settings.secret_key.encode(), norm.encode(), hashlib.sha256
    ).hexdigest()


PASSWORD_ITERATIONS = 310_000
LEGACY_PASSWORD_ITERATIONS = 120_000


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if len(parts) == 2:  # legacy prototype format
            salt, expected_hex = parts
            iterations = LEGACY_PASSWORD_ITERATIONS
        elif len(parts) == 4 and parts[0] == "pbkdf2_sha256":
            _, rounds, salt, expected_hex = parts
            iterations = int(rounds)
            if iterations < 100_000 or iterations > 2_000_000:
                return False
        else:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations).hex()
        return hmac.compare_digest(actual, expected_hex)
    except (ValueError, TypeError):
        return False


def needs_password_rehash(stored: str) -> bool:
    return not stored.startswith(f"pbkdf2_sha256${PASSWORD_ITERATIONS}$")


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


def verify_webhook_signature(payload: bytes, signature: str, secret: str, timestamp: str, event_id: str) -> bool:
    if not signature or not timestamp or not event_id:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - ts) > 300:
        return False
    signed_content = timestamp.encode() + b"." + event_id.encode() + b"." + payload
    expected = hmac.new(secret.encode(), signed_content, hashlib.sha256).hexdigest()
    provided = signature.replace("sha256=", "").strip()
    return hmac.compare_digest(expected, provided)


def create_access_token(payload: Dict[str, Any], ttl_seconds: int = 28800) -> str:
    data = {**payload, "exp": int(time.time()) + ttl_seconds}
    raw = json.dumps(data, separators=(",", ":"), sort_keys=True).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(settings.secret_key.encode(), b64.encode(), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def decode_access_token(token: str) -> Dict[str, Any]:
    try:
        b64, sig = token.split(".", 1)
        expected = hmac.new(
            settings.secret_key.encode(), b64.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise ValueError("Invalid signature")
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode())
        if data.get("exp", 0) <= int(time.time()):
            raise ValueError("Token expired")
        return data
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
        ) from exc


def get_current_user(authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token",
        )
    token = authorization.split(" ", 1)[1].strip()
    return decode_access_token(token)


def require_role(*roles: str):
    def _checker(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        if user.get("role") not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires one of roles: {', '.join(roles)}",
            )
        return user

    return _checker
