# Project
Clinic appointment booking agent (university capstone on agentic AI).
The student must understand every line. Simplicity beats cleverness.
The student works on Windows (PowerShell); give commands that work there.


# Planned stack (confirm or challenge, see "Recommendations")
Python 3.11, FastAPI, Pydantic, PostgreSQL (docker), Streamlit, pytest,
Docker Compose, OpenAI Python SDK used directly (models from .env),
OpenTelemetry + Prometheus + Tempo + Grafana for monitoring.


# How to work
- One task per prompt. Before coding, list the files you will create or
  change (max 5 bullets) and wait for my "go".
- Write only what is needed now. No speculative features, no dead code,
  no placeholder modules, no unused imports, no unused dependencies.
- Keep it simple. If two solutions work, choose the one with fewer files,
  fewer lines and fewer dependencies. Prefer plain functions over classes.
- Do not invent library functions or parameters. If unsure how an API works,
  check the installed package (pip show, help(), --help) or official docs,
  or tell me you are unsure.
- Pin dependency versions in requirements.txt.
- Never fabricate results. Report test or eval numbers only from commands
  you actually ran, and show the command and its output.
- Run the tests after every change. Never say "tests pass" without running.
- If a requirement is ambiguous, ask one question instead of guessing.


# Recommendations (you are free to disagree with me)
If you believe a different tool, library, structure or approach is clearly
better than what I asked for, say so BEFORE implementing: give your
recommendation, 2 or 3 reasons, and the trade-off, then wait for my decision.
Never silently substitute something else.


# Code style
- Type hints everywhere, short functions (under ~30 lines), clear names.
- One-line docstring per function; comments explain WHY, not WHAT.
- No secrets in code. Read config from environment variables.


# After every task
Explain each file you touched in 3 to 5 plain sentences, and give me the
one command that proves it works.
