import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest

_tmp = tempfile.TemporaryDirectory()
os.environ["HEMOLINK_DB_PATH"] = os.path.join(_tmp.name, "test_hemolink.db")
os.environ["HEMOLINK_SECRET_KEY"] = "test-secret-key-1234567890"
os.environ["HEMOLINK_BLOOD_BANK_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["HEMOLINK_ALLOWED_HOSTS"] = "localhost,127.0.0.1,testserver"

from fastapi.testclient import TestClient  # noqa: E402
from backend.app.main import app  # noqa: E402



class HemoLinkProductionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_cm = TestClient(app)
        cls.client = cls.client_cm.__enter__()

        st = cls.client.get("/api/v1/auth/setup-status")

        assert st.status_code == 200, st.text
        assert st.json()["needs_setup"] is True, (
            f"Expected a fresh test database, got: {st.json()}"
        )

        setup = cls.client.post(
            "/api/v1/auth/setup",
            json={
                "name": "Real Admin",
                "email": "admin@realbloodbank.org",
                "password": "StrongPassword!99",
            },
        )

        assert setup.status_code == 201, setup.text
        cls.headers = {
            "Authorization": f"Bearer {setup.json()['access_token']}"
        }

    @classmethod
    def tearDownClass(cls):
        cls.client_cm.__exit__(None, None, None)
        _tmp.cleanup()

    def test_setup_locked_after_first_admin(self):
        res = self.client.post(
            "/api/v1/auth/setup",
            json={"name": "Attacker", "email": "x@y.com", "password": "Password123!Long"},
        )
        self.assertEqual(res.status_code, 403)

    def test_01_clean_slate_dashboard_and_staff_creation(self):
        d = self.client.get("/api/v1/dashboard", headers=self.headers)
        self.assertEqual(d.status_code, 200)
        self.assertEqual(d.json()["kpis"]["total_donors"], 0)
        self.assertEqual(d.json()["kpis"]["active_blood_banks"], 0)

        staff = self.client.post(
            "/api/v1/auth/users",
            headers=self.headers,
            json={
                "name": "Bank Officer",
                "email": "officer@realbloodbank.org",
                "password": "BankPassword!99",
                "role": "coordinator",
            },
        )
        self.assertEqual(staff.status_code, 201)

    def test_donor_encryption_cooldown_and_sms_yes(self):
        res = self.client.post(
            "/api/v1/donors",
            headers=self.headers,
            json={
                "name": "Vikram Rao",
                "blood_group": "O-",
                "pin": "462001",
                "phone": "9812345678",
                "consent_given": True,
            },
        )
        self.assertEqual(res.status_code, 201)
        donor_id = res.json()["id"]
        req = self.client.post(
            "/api/v1/requests",
            headers=self.headers,
            json={
                "hospital_name": "City Trauma",
                "blood_group": "O-",
                "component": "PRBC",
                "units_required": 1,
                "location": "Bhopal 462001",
                "urgency": "Critical",
            },
        )
        req_id = req.json()["id"]
        premature_fulfilment = self.client.patch(
            f"/api/v1/requests/{req_id}/status",
            headers=self.headers,
            json={"status": "Fulfilled"},
        )
        self.assertEqual(premature_fulfilment.status_code, 409)

        blocked_notify = self.client.post(
            f"/api/v1/requests/{req_id}/notify",
            headers=self.headers,
            json={"donor_ids": [donor_id]},
        )
        self.assertEqual(blocked_notify.json()["sent_count"], 0)

        # Consent alone is not enough; authorized staff must verify medical clearance.
        clear = self.client.patch(
            f"/api/v1/donors/{donor_id}/medical-clearance",
            headers=self.headers,
            json={"medical_cleared": True},
        )
        self.assertEqual(clear.status_code, 200)

        notify = self.client.post(
            f"/api/v1/requests/{req_id}/notify",
            headers=self.headers,
            json={"donor_ids": [donor_id]},
        )
        self.assertEqual(notify.json()["sent_count"], 1)

        sms_res = self.client.post(
            "/api/v1/sms/webhook",
            json={"from_phone": "9812345678", "body": f"YES {req_id}"},
        )
        self.assertEqual(sms_res.status_code, 200)
        self.assertEqual(sms_res.json()["decision"], "YES")
        extra_notify = self.client.post(
            f"/api/v1/requests/{req_id}/notify",
            headers=self.headers,
            json={"donor_ids": [donor_id]},
        )
        self.assertEqual(extra_notify.status_code, 409)

        # Record donation -> 90-day cooldown excludes donor
        self.client.post(f"/api/v1/donors/{donor_id}/record-donation", headers=self.headers, json={})
        match = self.client.get(
            "/api/v1/requests/match?blood_group=O-&component=PRBC&pin=462001",
            headers=self.headers,
        )
        self.assertNotIn(donor_id, [d["id"] for d in match.json()["donors"]])

    def test_blood_bank_webhook_hmac_and_reservation(self):
        bb = self.client.post(
            "/api/v1/blood-banks",
            headers=self.headers,
            json={
                "name": "AIIMS Bhopal Blood Centre",
                "license_no": "MP-BB-AIIMS-99",
                "city": "Bhopal",
                "pin": "462020",
            },
        )
        self.assertEqual(bb.status_code, 201)
        bank_id = bb.json()["id"]
        api_key = bb.json()["api_key"]

        bank_staff = self.client.post(
            "/api/v1/auth/users",
            headers=self.headers,
            json={
                "name": "Blood Bank Officer",
                "email": "bank-officer@example.org",
                "password": "BankOfficer!2026",
                "role": "blood_bank",
                "blood_bank_id": bank_id,
            },
        )
        self.assertEqual(bank_staff.status_code, 201, bank_staff.text)
        bank_login = self.client.post(
            "/api/v1/auth/login",
            json={"email": "bank-officer@example.org", "password": "BankOfficer!2026"},
        )
        bank_headers = {"Authorization": f"Bearer {bank_login.json()['access_token']}"}

        bank_donor = self.client.post(
            "/api/v1/donors",
            headers=bank_headers,
            json={
                "name": "Bank Registered Donor",
                "blood_group": "AB-",
                "pin": "462020",
                "phone": "9812345679",
                "consent_given": True,
            },
        )
        self.assertEqual(bank_donor.status_code, 201, bank_donor.text)
        bank_donor_id = bank_donor.json()["id"]
        clear_bank_donor = self.client.patch(
            f"/api/v1/donors/{bank_donor_id}/medical-clearance",
            headers=bank_headers,
            json={"medical_cleared": True},
        )
        self.assertEqual(clear_bank_donor.status_code, 200)
        self.assertEqual(len(self.client.get("/api/v1/donors", headers=bank_headers).json()["donors"]), 1)

        payload = json.dumps(
            {"items": [{"blood_group": "AB-", "component": "PRBC", "units_available": 4, "units_reserved": 0}]}
        ).encode()
        timestamp = str(int(time.time()))
        event_id = "event-inventory-001"
        sig = hmac.new(bb.json()["webhook_secret"].encode(), timestamp.encode() + b"." + event_id.encode() + b"." + payload, hashlib.sha256).hexdigest()

        sync = self.client.post(
            "/api/v1/blood-banks/webhook/inventory",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "X-API-Key": api_key,
                "X-HemoLink-Signature": f"sha256={sig}",
                "X-HemoLink-Timestamp": timestamp,
                "X-HemoLink-Event-ID": event_id,
            },
        )
        self.assertEqual(sync.status_code, 200)
        replay = self.client.post(
            "/api/v1/blood-banks/webhook/inventory",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "X-API-Key": api_key,
                "X-HemoLink-Signature": f"sha256={sig}",
                "X-HemoLink-Timestamp": timestamp,
                "X-HemoLink-Event-ID": event_id,
            },
        )
        self.assertEqual(replay.status_code, 409)

        stale_ts = str(int(time.time()) - 600)
        stale_event_id = "event-inventory-stale"
        stale_sig = hmac.new(bb.json()["webhook_secret"].encode(), stale_ts.encode() + b"." + stale_event_id.encode() + b"." + payload, hashlib.sha256).hexdigest()
        stale = self.client.post(
            "/api/v1/blood-banks/webhook/inventory",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "X-API-Key": api_key,
                "X-HemoLink-Signature": f"sha256={stale_sig}",
                "X-HemoLink-Timestamp": stale_ts,
                "X-HemoLink-Event-ID": stale_event_id,
            },
        )
        self.assertEqual(stale.status_code, 401)

        req = self.client.post(
            "/api/v1/requests",
            headers=self.headers,
            json={
                "hospital_name": "AIIMS Trauma",
                "blood_group": "AB-",
                "component": "PRBC",
                "units_required": 1,
                "location": "Saket Nagar, Bhopal 462020",
                "urgency": "Critical",
                "blood_bank_id": bank_id,
            },
        )
        req_id = req.json()["id"]
        notify = self.client.post(
            f"/api/v1/requests/{req_id}/notify",
            headers=self.headers,
            json={"donor_ids": [bank_donor_id]},
        )
        self.assertEqual(notify.json()["sent_count"], 1)
        donor_reply = self.client.post(
            "/api/v1/sms/webhook",
            json={"from_phone": "9812345679", "body": f"YES {req_id}"},
        )
        self.assertEqual(donor_reply.status_code, 200)
        candidates = self.client.get(
            f"/api/v1/blood-banks/{bank_id}/donor-candidates",
            headers=bank_headers,
        )
        self.assertEqual(candidates.status_code, 200)
        self.assertEqual(candidates.json()["candidates"][0]["id"], bank_donor_id)
        record = self.client.post(
            f"/api/v1/donors/{bank_donor_id}/record-donation",
            headers=bank_headers,
            json={},
        )
        self.assertEqual(record.status_code, 200)

        mismatch = self.client.post(
            f"/api/v1/blood-banks/{bank_id}/reserve",
            headers=self.headers,
            json={"request_id": req_id, "blood_group": "O+", "component": "PRBC", "units": 1},
        )
        self.assertEqual(mismatch.status_code, 409)

        reserve = self.client.post(
            f"/api/v1/blood-banks/{bank_id}/reserve",
            headers=self.headers,
            json={"request_id": req_id, "blood_group": "AB-", "component": "PRBC", "units": 1},
        )
        self.assertEqual(reserve.status_code, 200)
        self.assertEqual(reserve.json()["status"], "Bank Reserved")


if __name__ == "__main__":
    unittest.main()
