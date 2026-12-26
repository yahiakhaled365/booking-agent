# Harbor Clinic booking agent

An assistant that finds, books, moves and cancels clinic visits. Every booking change waits for the
patient's approval. All data is synthetic. Do not enter real patient information.

## Start

You need Docker Desktop and Python 3.11.

```powershell
python setup_env.py
```

Put your model provider key after `LLM_API_KEY=` in `.env`, never in `.env.example`.

```powershell
git config core.hooksPath .githooks
```

```powershell
docker compose up --build -d --wait
```

| Page | Address |
|---|---|
| Portal | http://localhost:8501 |
| Monitoring (login in `.env`) | http://localhost:3000 |

Stop with `docker compose stop`. Never use `docker compose down -v`: it deletes the bookings and the spending record.

## Where things are

| Topic | File |
|---|---|
| **Project report** | [docs/Harbor-Clinic-Project-Report.pdf](docs/Harbor-Clinic-Project-Report.pdf) |
| Use, accounts and tests | [docs/harbor-clinic.md](docs/harbor-clinic.md) |
| Design decisions | [docs/decisions.md](docs/decisions.md) |
| Evaluation and experiments | [docs/evaluation.md](docs/evaluation.md) |
| Security model and benchmark | [docs/security.md](docs/security.md) |
| Monitoring and simulation | [docs/monitoring.md](docs/monitoring.md) |
| Changes after the report was submitted | [docs/evaluation.md](docs/evaluation.md#changes-after-the-trials) |
| Problems found and their causes | [docs/findings.md](docs/findings.md) |
| Study guide and code guide | [docs/study-guide.md](docs/study-guide.md), [docs/code-guide.md](docs/code-guide.md) |
