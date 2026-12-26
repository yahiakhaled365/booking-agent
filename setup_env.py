"""Create .env, or add missing settings to it, without changing or printing existing values."""

import secrets
from pathlib import Path


def merge(template: str, current: str) -> str:
    """Append unset template entries, generating every local password and token."""
    known = dict(line.split("=", 1) for line in current.splitlines() if "=" in line and line[0] != "#")
    names = {line.split("=")[0] for line in template.splitlines()}
    lines = [line for line in current.splitlines() if known.get(line[:-1], line) or line[:-1] not in names]
    for line in template.splitlines():
        name, separator, value = line.partition("=")
        if separator and line[0] != "#" and not known.get(name):
            if name.endswith(("_PASSWORD", "_TOKEN")):
                value = secrets.token_hex(32)
            lines.append(f"{name}={value}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    root = Path(__file__).parent
    env = root / ".env"
    text = env.read_text(encoding="utf8") if env.exists() else ""
    env.write_text(merge((root / ".env.example").read_text(encoding="utf8"), text), encoding="utf8")
    print(".env is ready. Set LLM_API_KEY yourself if it is blank.")
