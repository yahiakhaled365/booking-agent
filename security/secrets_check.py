"""Stop local secrets from entering Git. Prints names and paths only, never a value."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET = re.compile(r"^([A-Z0-9_]*(?:KEY|PASSWORD|TOKEN))=[ \t]*(\S.*)$", re.M)


def git(*args: str) -> bytes:
    """Read from the index, which is what a commit would contain."""
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def problems(staged: dict[str, bytes], local: str) -> list[str]:
    """Find a private file, a filled template or a copied local value."""
    found = [f"{path} must not be tracked" for path in staged if Path(path).name == ".env"]
    template = staged.get(".env.example", b"").decode()
    found += [f"{name} must be blank in .env.example" for name, _ in SECRET.findall(template)]
    for name, value in SECRET.findall(local):
        # Short values would match ordinary words.
        if len(value.strip()) >= 12:
            found += [f"{path} contains the local {name}" for path, data in staged.items()
                      if value.strip().encode() in data]
    return found


def main() -> None:
    """Check every tracked file in the index."""
    paths = [p for p in git("ls-files", "-z").decode().split("\0") if p]
    staged = {path: git("show", f":{path}") for path in paths}
    env = ROOT / ".env"
    found = problems(staged, env.read_text(encoding="utf-8-sig") if env.exists() else "")
    print("\n".join(found) or f"No local secrets in {len(staged)} tracked files")
    if found:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
