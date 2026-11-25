import uuid
from typing import Dict

import httpx

from ..config import settings


class SMSGateway:
    """Provider-agnostic SMS sender supporting mock, Twilio, and MSG91 (India DLT)."""

    def send_sms(self, to_e164: str, message: str) -> Dict[str, str]:
        provider = settings.sms_provider.lower()
        if provider == "twilio":
            return self._send_twilio(to_e164, message)
        if provider == "msg91":
            return self._send_msg91(to_e164, message)
        return self._send_mock(to_e164, message)

    def _send_mock(self, to_e164: str, message: str) -> Dict[str, str]:
        return {
            "provider": "mock",
            "message_id": f"mock-{uuid.uuid4().hex[:12]}",
            "status": "queued",
        }

    def _send_twilio(self, to_e164: str, message: str) -> Dict[str, str]:
        if not (settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number):
            raise RuntimeError("Twilio credentials are not configured")
        url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json"
        resp = httpx.post(
            url,
            auth=(settings.twilio_account_sid, settings.twilio_auth_token),
            data={
                "From": settings.twilio_from_number,
                "To": to_e164,
                "Body": message,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return {"provider": "twilio", "message_id": data.get("sid", ""), "status": data.get("status", "sent")}

    def _send_msg91(self, to_e164: str, message: str) -> Dict[str, str]:
        if not settings.msg91_auth_key:
            raise RuntimeError("MSG91_AUTH_KEY is not configured")
        mobile = to_e164.lstrip("+")
        resp = httpx.post(
            "https://control.msg91.com/api/v5/flow/",
            headers={
                "authkey": settings.msg91_auth_key,
                "content-type": "application/json",
            },
            json={
                "template_id": settings.msg91_template_id,
                "sender": settings.msg91_sender_id,
                "short_url": "0",
                "mobiles": mobile,
                "message": message,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return {"provider": "msg91", "message_id": data.get("request_id", ""), "status": "sent"}


sms_gateway = SMSGateway()
