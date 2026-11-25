# HemoLink — deployable pilot release

HemoLink is a blood-bank coordination application with a FastAPI backend and a single-page web interface. This release hardens the uploaded prototype for a **controlled pilot**. It is not a certified clinical system and must not make transfusion or donor-eligibility decisions without qualified human review.

## What is included

- Admin, coordinator, and blood-bank user accounts.
- Donor records with encrypted phone numbers, explicit consent, opt-out handling, and a separate medical-clearance step.
- Blood requests and status tracking.
- Blood-bank inventory updates by staff or signed machine-to-machine webhook.
- Request matching against fresh stock (default maximum inventory age: 6 hours).
- Donor matching with a 90-day default donation cooldown.
- RBC compatibility lookup is only applied to PRBC. Other components use exact blood-group matching; configure any additional clinical rules only after review by qualified transfusion-medicine professionals.
- SMS provider adapters for mock development, MSG91, and Twilio.
- Audit events, readiness checks, security headers, and replay-protected bank inventory webhooks.

## Important deployment boundary

The webhook is an integration interface, **not an automatic connection to e-RaktKosh or any blood bank's software**. Each participating blood bank must approve the integration and provide an authorized technical interface or adapter that can read its inventory and send the signed payload to HemoLink. Do not scrape portals or connect to a bank system without written authorization.

Before handling real requests, obtain the required approvals from each blood bank/hospital, verify blood-bank licences and staff identities, complete a privacy/security review, establish donor consent and retention procedures, and validate the workflow with qualified clinical staff. HemoLink does not confirm compatibility, reserve physical blood products in a bank's source system, perform cross-matching, or replace clinical verification. Do not put patient names, phone numbers, Aadhaar numbers, or other direct identifiers in `clinical_notes`; store only the minimum operational detail required.

## Run locally (development)

Requirements: Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
python -m pytest -q
uvicorn backend.app.main:app --reload --host 127.0.0.1 --port 8000
```

Open `http://localhost:8000`. The first user can complete initial admin setup. The mock SMS provider is available only outside production.

On Windows, the existing `run.bat` helper creates a virtual environment and starts the local app.

## Production deployment (single-instance pilot)

This Compose setup runs one HemoLink instance with a persistent SQLite volume and Caddy-managed HTTPS. **Do not scale the app to multiple replicas** while using SQLite. For a larger deployment, migrate to PostgreSQL, add a durable background job queue for SMS delivery, centralized rate limiting, and a managed secrets service before scaling.

### 1. Prepare a Linux VPS

- Use a supported Linux distribution and a domain name.
- Point the domain's A/AAAA records to the VPS.
- Allow inbound TCP ports 80 and 443; restrict SSH.
- Install Docker Engine and the Docker Compose plugin.
- Keep the host patched and restrict shell access to trusted operators.

### 2. Create production secrets

Copy the example file and edit it:

```bash
cp .env.example .env
```

Generate four independent values:

```bash
openssl rand -hex 32  # HEMOLINK_SECRET_KEY
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # HEMOLINK_ENCRYPTION_KEY
openssl rand -hex 32  # HEMOLINK_SMS_WEBHOOK_TOKEN
openssl rand -hex 32  # HEMOLINK_BOOTSTRAP_TOKEN
```

Set the generated values respectively as:

- `HEMOLINK_SECRET_KEY`
- `HEMOLINK_ENCRYPTION_KEY`
- `HEMOLINK_SMS_WEBHOOK_TOKEN`
- `HEMOLINK_BOOTSTRAP_TOKEN` (enter it only during first-admin setup; keep it configured in the service environment)

The encryption key must be backed up securely and remain unchanged across restarts. Losing it makes encrypted donor phone numbers and encrypted bank webhook secrets unreadable. Changing it requires a controlled data re-encryption migration.

Set at least:

```dotenv
HEMOLINK_ENV=production
HEMOLINK_DB_PATH=/app/data/hemolink.db
HEMOLINK_ALLOWED_ORIGINS=https://your-real-domain.example
HEMOLINK_ALLOWED_HOSTS=your-real-domain.example,localhost,127.0.0.1
HEMOLINK_DONOR_COOLDOWN_DAYS=90
HEMOLINK_INVENTORY_MAX_AGE_HOURS=6
HEMOLINK_DONOR_ALERT_TTL_HOURS=2
HEMOLINK_SMS_PROVIDER=msg91
HEMOLINK_DOMAIN=your-real-domain.example
```

Then configure the MSG91 credentials and approved DLT template, or configure all required Twilio credentials. Production refuses to start with the mock SMS provider, missing secrets, an invalid encryption key, or wildcard CORS origins. Never paste secrets into source control, tickets, screenshots, or chat.

### 3. Start the service

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f hemolink
```

Open `https://your-real-domain.example`. Complete first-admin setup immediately, then create individual staff accounts. Production API documentation endpoints are disabled.

Readiness check: `https://your-real-domain.example/health/ready`

### 4. Persistence and backups

The `hemolink_data` Docker volume stores the SQLite database. Keep one app replica. Back up the database and encryption key separately, encrypt backups, restrict access, and regularly test restore procedures. Do not copy a live `.db` file without using SQLite's backup API or a consistent filesystem snapshot.

The database volume is not automatically encrypted by SQLite. Use encrypted host storage where available, and encrypt off-site backups separately.

A basic backup from the host:

```bash
docker compose exec -T hemolink python -c "import sqlite3; s=sqlite3.connect('/app/data/hemolink.db'); d=sqlite3.connect('/app/data/backup.db'); s.backup(d); d.close(); s.close()"
docker cp "$(docker compose ps -q hemolink)":/app/data/backup.db ./backup.db
docker compose exec -T hemolink rm -f /app/data/backup.db
```

Move the resulting backup to encrypted off-site storage, then remove the temporary in-container backup after verifying the copy.

## Connecting a blood bank

### 1. Register the institution

An admin uses **Blood Banks → Connect blood bank** or calls:

`POST /api/v1/blood-banks`

Example body:

```json
{
  "name": "Example District Blood Centre",
  "license_no": "STATE-LICENSE-123",
  "city": "Bhopal",
  "pin": "462001",
  "contact_phone": "+91XXXXXXXXXX"
}
```

The response includes:
- `id`: HemoLink's bank identifier.
- `api_key`: bank-specific API credential.
- `webhook_secret`: bank-specific HMAC signing secret.

The API key and webhook secret are shown only once. Share them with the bank's authorized integration engineer through a secure channel. Do not send them over ordinary email or messaging. If either is lost or exposed, an admin can call `POST /api/v1/blood-banks/{bank_id}/rotate-credentials`; rotation invalidates both old credentials.

### 2. Configure the bank adapter

The bank's adapter should read inventory from the bank's approved source system, normalize it to the HemoLink component codes, and POST a complete inventory snapshot to:

`POST https://your-real-domain.example/api/v1/blood-banks/webhook/inventory`

Supported blood groups: `A+`, `A-`, `B+`, `B-`, `AB+`, `AB-`, `O+`, `O-`.

Supported component codes: `WB`, `PRBC`, `FFP`, `PLT`.

Example request body (sign the exact UTF-8 bytes that are sent):

```json
{
  "items": [
    {
      "blood_group": "O+",
      "component": "PRBC",
      "units_available": 8,
      "units_reserved": 1
    }
  ]
}
```

Required headers:

- `Content-Type: application/json`
- `X-API-Key: <bank-specific API key>`
- `X-HemoLink-Timestamp: <Unix timestamp in seconds>`
- `X-HemoLink-Event-ID: <unique ID for this delivery; never reuse>`
- `X-HemoLink-Signature: sha256=<hex HMAC-SHA256>`

The signature is calculated over:

```text
timestamp + "." + event_id + "." + exact_raw_request_body
```

using the bank's `webhook_secret` as the HMAC key. The timestamp must be within five minutes of HemoLink server time. Event IDs are recorded and duplicate events are rejected with HTTP 409. Use a new unique event ID for every delivery attempt; when retrying a delivery, send a new event ID and the same current snapshot.

Python signing example:

```python
import hashlib
import hmac
import json
import time
import uuid
import requests

body = json.dumps(
    {"items": [{"blood_group": "O+", "component": "PRBC",
                "units_available": 8, "units_reserved": 1}]},
    separators=(",", ":"),
).encode("utf-8")

timestamp = str(int(time.time()))
event_id = str(uuid.uuid4())
signed = timestamp.encode() + b"." + event_id.encode() + b"." + body
signature = hmac.new(
    BANK_WEBHOOK_SECRET.encode(), signed, hashlib.sha256
).hexdigest()

response = requests.post(
    HEMOLINK_URL + "/api/v1/blood-banks/webhook/inventory",
    data=body,
    headers={
        "Content-Type": "application/json",
        "X-API-Key": BANK_API_KEY,
        "X-HemoLink-Timestamp": timestamp,
        "X-HemoLink-Event-ID": event_id,
        "X-HemoLink-Signature": "sha256=" + signature,
    },
    timeout=10,
)
response.raise_for_status()
```

Send a complete, authoritative snapshot at a defined interval. Inventory older than `HEMOLINK_INVENTORY_MAX_AGE_HOURS` is excluded from matching. The default is six hours; agree on a refresh interval and outage procedure with each bank. Do not treat a HemoLink reservation as a confirmed reservation in the bank's source system unless the bank has separately implemented that two-way reservation integration.

## SMS setup

- Outbound messages use `HEMOLINK_SMS_PROVIDER=msg91` or `twilio`.
- MSG91 must be configured with the correct sender ID, approved DLT template and required variables for India.
- Configure the provider's inbound webhook or a trusted relay to POST normalized JSON to `POST /api/v1/sms/webhook`.
- Every production inbound request must include `X-HemoLink-SMS-Token` equal to `HEMOLINK_SMS_WEBHOOK_TOKEN`.
- If the SMS provider cannot attach this header, use a small trusted relay that verifies the provider's native webhook signature first, then forwards to HemoLink. Do not expose the inbound endpoint without authentication.
- Supported donor commands include `YES [REQUEST_ID]`, `NO [REQUEST_ID]`, `CONSENT`, `AVAILABLE`, `UNAVAILABLE`, `STATUS`, and `STOP`.
- SMS-registered donors must explicitly confirm consent, be assigned to an institution by an administrator/coordinator, and complete the institution's medical-clearance process before matching.

A simple shared token is not a substitute for verifying a provider's native webhook signature. Configure the relay before enabling real inbound SMS.

## Roles and donor safety

- `admin`: platform administration and initial setup.
- `coordinator`: donor/request coordination.
- `blood_bank`: access scoped to its own inventory, assigned requests, and donors registered at that institution.
- New donors must explicitly consent. SMS registration does not imply consent.
- Donors are not eligible for matching until authorized staff record medical clearance and the configured cooldown has elapsed.
- Unanswered donor alerts expire after `HEMOLINK_DONOR_ALERT_TTL_HOURS` (default two hours); coordinators can then notify additional candidates.
- `STOP` disables alerts and revokes recorded consent; `CONSENT`/`START` can opt a donor back in, but does not create medical clearance.
- A positive SMS response is an expression of willingness, not a clinical clearance or confirmed donation.
- Final eligibility, blood grouping, component compatibility, physical stock, cross-match, and transfusion decisions remain with qualified blood-bank/hospital staff.

## Migrating records from the uploaded prototype

The uploaded archive included a populated SQLite database and a `.env` file containing cryptographic secrets. Treat those original secrets as exposed; do not reuse them for a public deployment.

If you **do not need the old test/demo records**, start with a fresh empty production database and new secrets. This is the safest option.

If you **must preserve existing donor records**: note that the uploaded SQLite file did not decrypt with the encryption key in the uploaded `.env` during validation. You must identify the exact key that encrypted those donor records before attempting migration. The re-key utility aborts without committing if it cannot decrypt a donor record.

1. Stop the old application and make a verified backup of `data/hemolink.db`.
2. Create the new `HEMOLINK_SECRET_KEY` and `HEMOLINK_ENCRYPTION_KEY` values for the new deployment.
3. Run the included re-key utility against the copied old database before starting the new version:

```bash
export HEMOLINK_DB_PATH=/absolute/path/to/copied/hemolink.db
export OLD_HEMOLINK_ENCRYPTION_KEY='<old key from the original local .env>'
export NEW_HEMOLINK_ENCRYPTION_KEY='<new Fernet key from the new .env>'
export NEW_HEMOLINK_SECRET_KEY='<new secret from the new .env>'
python scripts/rekey_database.py
```

4. Start the new application against that database. Its schema migration deliberately disables legacy donor availability, consent and medical-clearance flags. Every existing donor must reconfirm consent and receive fresh institution-verified medical clearance before matching.
5. Rotate each blood bank's API key and webhook secret using the admin credential-rotation endpoint. Re-create any old blood-bank staff accounts that were not linked to a bank ID.
6. Verify donor phone decryption, login, inventory sync, backups and audit history before allowing operational use.

The utility changes donor phone encryption and phone lookup hashes in one database transaction. It does not recover data if the old encryption key is unavailable. Never run it against the only copy of your database.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The automated suite covers initial admin setup, role creation, donor encryption and cooldown, consent/medical-clearance gating, signed bank inventory sync, stale webhook rejection, replay rejection, and stock reservation validation.

## Known limitations before a wider rollout

1. SQLite is appropriate only for a low-volume single-instance pilot. PostgreSQL and migration tooling are required before horizontal scaling.
2. SMS sends are synchronous. Add a durable queue, retry policy, delivery-status callbacks and dead-letter handling before high-volume operation.
3. Add centralized login/API rate limiting, MFA for administrators, password reset/invitation flows, and a secrets manager before broad public exposure.
4. Complete a security assessment, penetration test, privacy impact assessment, data-retention/deletion policy, consent evidence workflow, incident-response plan, and disaster-recovery test.
5. Add formal institution onboarding, licence verification, signed agreements, verified staff identity, and a bank-side reservation/confirmation protocol.
6. Compatibility and donor eligibility rules require clinical review and validation against the applicable Indian blood-bank protocols. This software is not a substitute for them.
7. A separate hospital role/portal and automated hospital identity verification are not included in this pilot; authorized coordinators create and manage hospital requests.
8. Actual bank-side reservation confirmation and a tested adapter for each institution's authorized inventory system are still required.
