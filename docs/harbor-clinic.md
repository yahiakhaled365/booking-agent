# Harbor Clinic

Run from the repository root in Windows PowerShell. Use Docker Desktop with Linux containers.
Create or update the ignored `.env` file. The script adds missing settings, generates every
local password and token, and never changes or prints an existing value.

```powershell
python setup_env.py
```

Set LLM_API_KEY in `.env` yourself. DEMO_MODE=1 lets anyone on this computer pick a synthetic
patient. Set it to 0 to require patient accounts. Use only the simulated roster. Grafana listens
on localhost port 3000 with the generated GRAFANA_PASSWORD. See [monitoring](monitoring.md).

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

On a new, empty public database the bootstrap job creates shared accounting. A missing ledger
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

Create an individual account once. The command asks for a password of at least 12 characters.

```powershell
docker compose run --rm tools -m app.accounts nurse.one --staff
```

Use `--patient ID` for a patient login and `--remove` to delete an account. Running it again
resets the password and ends open sessions.

Switch to Staff, sign in and filter by Open or Closed. Review the relevant
request and audit events. Record a short resolution without credentials or medical details.
Closing a case records an audit event. It cannot change a booking, approve a patient request
or notify someone. Sign out after review.

With DEMO_MODE=1 the selector is a demo impersonation facility. With 0 it disappears, demo
tokens stop working and patients sign in. The API checks random session credentials and action
ownership. POST /chat and the decision routes require X-Session-Token from POST /login or
POST /demo/session. Staff routes including GET /escalations require X-Staff-Token from
POST /staff/login. Logins, failures and case views are kept in the append-only access_log table.
All ports are local. Add a TLS reverse proxy before exposing the portal beyond this computer.

After changing FAQ files, refresh the index without a rebuild.

```powershell
docker compose run --rm bootstrap
```

## Offline checks

```powershell
docker compose run --rm --no-deps -T ui python -B -m unittest -q checks
docker compose run --rm -T -e LLM_API_KEY=offline -e LLM_BASE_URL=http://localhost:1 tools -m pytest -q -p no:cacheprovider tests
```

Use a database with pgvector installed. The regression suite creates isolated schemas.
The [patient screenshot](screenshots/patient.png) and [staff screenshot](screenshots/staff.png)
show synthetic data from the test project. [Usability protocol](usability.md).
