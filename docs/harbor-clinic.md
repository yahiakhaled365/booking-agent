# Harbor Clinic

Run from the repository root in Windows PowerShell. Use Docker Desktop with Linux containers.
For a new checkout, copy the template only if a local file does not exist.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set private local database and provider values in the ignored .env file before starting.
For staff access set STAFF_ACCESS_KEY to a random ASCII value from your password manager.
The key is checked by FastAPI. Leaving it blank disables staff access. Do not share it with patients.
Use only the simulated roster on a trusted local computer.
Set a separate private GRAFANA_PASSWORD before the first start for access to
[monitoring dashboards](monitoring.md). Grafana listens on localhost port 3000.

```powershell
docker compose up --build -d --wait
docker compose ps
Start-Process http://localhost:8501
```

After building, `docker compose up` starts the same stack. Rebuild after source changes
because the images contain application code. The first build downloads dependencies
and the embedding model. No individual model request is needed for startup.
Use `docker compose down` to stop the project and retain the database volume.
The UI port can be changed with UI_PORT. API_PORT controls the backend host port.

On a new, empty public database the API bootstraps shared accounting. A missing ledger
for an existing clinic requires operator investigation before using paid features.
See [evaluation safeguards](evaluation.md). Sending chat can spend provider credit.
Switching patients, navigating, refreshing, reviewing and deciding use no model calls.

## Patient walkthrough

1. Choose a synthetic identity. A recent conversation for that identity resumes automatically.
   Use New conversation to start with a clean history. Resolve outstanding proposals first.
2. Pick a suggestion or appointment shortcut, edit the request and send it once.
   The mode applies at submission. Assisted immediately handles requested preference
   and queue changes. Guided asks for a separate review of those changes.
3. Inspect the assistant response and expand its technical details to see specialist
   activity. Confidence reflects error counts and steps. It is not a measure of clinical accuracy.
4. Review the time in Cairo, doctor, cost and referral terms where applicable.
   Approve or reject within ten minutes. A move has one decision for both visits.
   Review the actual execution outcome. Refresh after a timeout instead of sending a second request.
5. Check the waitlist for offers. No notification is sent and a free time can be taken
   by someone else. A booking always requires approval.

## Staff walkthrough

Switch to Staff, enter the private key and filter by Open or Closed. Review the relevant
request and audit events. Record a short resolution without credentials or medical details.
Closing a case records an audit event. It cannot change a booking, approve a patient request
or notify someone. Sign out after review.

The selector is a demo impersonation facility. Anyone with access to the demo can select
a synthetic patient. The API checks random session credentials and action ownership.
The existing HTTP chat and decision routes now require X-Session-Token from
POST /demo/session. The selected session and patient must match. The UI uses
POST /me/chat with a request UUID and mode, GET /me and the decision endpoints.
Staff routes including GET /escalations require X-Staff-Key.
Keep both services local. Phase 13 must add authenticated individual identities, transport
security, proper role assignment, credential rotation and retention controls.

## Offline checks

```powershell
docker compose run --rm --no-deps -T ui python -B -m unittest -q checks
docker compose run --rm --no-deps -T -e LLM_API_KEY=offline -e LLM_BASE_URL=http://localhost:1 `
  -v "${PWD}/evals:/app/evals:ro" api python -B -m pytest -q -p no:cacheprovider tests
```

Use a database with pgvector installed. The regression suite creates isolated schemas.
The [patient screenshot](screenshots/patient.png) and [staff screenshot](screenshots/staff.png)
show synthetic data from the test project. [Usability protocol](usability.md).
