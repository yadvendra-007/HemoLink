import os
from dotenv import load_dotenv
from dataclasses import dataclass
from cryptography.fernet import Fernet

load_dotenv()


def _required_secret(name: str, *, minimum: int = 32) -> str:
    value = os.getenv(name, "").strip()
    if len(value) < minimum:
        raise RuntimeError(f"{name} must be configured with at least {minimum} characters in production")
    return value


@dataclass
class Settings:
    env: str = os.getenv("HEMOLINK_ENV", "development").lower()
    db_path: str = os.getenv("HEMOLINK_DB_PATH", "./data/hemolink.db")
    secret_key: str = os.getenv("HEMOLINK_SECRET_KEY", "").strip() or "local-development-only-change-me"
    encryption_key: str = os.getenv("HEMOLINK_ENCRYPTION_KEY", "").strip() or Fernet.generate_key().decode()
    sms_webhook_token: str = os.getenv("HEMOLINK_SMS_WEBHOOK_TOKEN", "")
    bootstrap_token: str = os.getenv("HEMOLINK_BOOTSTRAP_TOKEN", "")
    donor_cooldown_days: int = int(os.getenv("HEMOLINK_DONOR_COOLDOWN_DAYS", "90"))
    inventory_max_age_hours: int = int(os.getenv("HEMOLINK_INVENTORY_MAX_AGE_HOURS", "6"))
    donor_alert_ttl_hours: int = int(os.getenv("HEMOLINK_DONOR_ALERT_TTL_HOURS", "2"))
    sms_provider: str = os.getenv("HEMOLINK_SMS_PROVIDER", "mock").lower()
    twilio_account_sid: str = os.getenv("TWILIO_ACCOUNT_SID", "")
    twilio_auth_token: str = os.getenv("TWILIO_AUTH_TOKEN", "")
    twilio_from_number: str = os.getenv("TWILIO_FROM_NUMBER", "")
    msg91_auth_key: str = os.getenv("MSG91_AUTH_KEY", "")
    msg91_sender_id: str = os.getenv("MSG91_SENDER_ID", "HEMOLK")
    msg91_template_id: str = os.getenv("MSG91_TEMPLATE_ID", "")
    allowed_origins: tuple = tuple(x.strip() for x in os.getenv("HEMOLINK_ALLOWED_ORIGINS", "http://localhost:8000").split(",") if x.strip())
    allowed_hosts: tuple = tuple(x.strip() for x in os.getenv("HEMOLINK_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",") if x.strip())


settings = Settings()

if settings.env == "production":
    settings.secret_key = _required_secret("HEMOLINK_SECRET_KEY")
    settings.sms_webhook_token = _required_secret("HEMOLINK_SMS_WEBHOOK_TOKEN")
    settings.bootstrap_token = _required_secret("HEMOLINK_BOOTSTRAP_TOKEN")
    if not os.getenv("HEMOLINK_ENCRYPTION_KEY"):
        raise RuntimeError("HEMOLINK_ENCRYPTION_KEY must be set and persisted across restarts")
    try:
        Fernet(settings.encryption_key.encode())
    except Exception as exc:
        raise RuntimeError("HEMOLINK_ENCRYPTION_KEY must be a valid Fernet key") from exc
    if settings.sms_provider == "mock":
        raise RuntimeError("Mock SMS provider is not permitted in production")
    if settings.sms_provider == "msg91" and not all([settings.msg91_auth_key, settings.msg91_sender_id, settings.msg91_template_id]):
        raise RuntimeError("MSG91 auth key, sender ID, and DLT template ID are required in production")
    if settings.sms_provider == "twilio" and not all([settings.twilio_account_sid, settings.twilio_auth_token, settings.twilio_from_number]):
        raise RuntimeError("Twilio account SID, auth token, and from number are required in production")
    if not settings.allowed_origins or "*" in settings.allowed_origins:
        raise RuntimeError("Set explicit HEMOLINK_ALLOWED_ORIGINS in production")
    if not settings.allowed_hosts or "*" in settings.allowed_hosts:
        raise RuntimeError("Set explicit HEMOLINK_ALLOWED_HOSTS in production")
    if settings.donor_cooldown_days < 1 or settings.inventory_max_age_hours < 1 or settings.donor_alert_ttl_hours < 1:
        raise RuntimeError("Cooldown, inventory freshness, and alert TTL settings must be positive")
