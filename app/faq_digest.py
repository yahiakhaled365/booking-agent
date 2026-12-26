"""Approve FAQ files by content digest. Standard library only, so it also runs on the host."""

import hashlib
import json
from pathlib import Path

MANIFEST = "approved.json"


def digest(path: Path) -> str:
    """Hash decoded text so Windows line endings do not change the result."""
    return hashlib.sha256(path.read_text(encoding="utf-8-sig").encode()).hexdigest()


def approve(folder: Path) -> None:
    """Record every current file after a person has reviewed it."""
    digests = {path.name: digest(path) for path in sorted(folder.glob("*.md"))}
    (folder / MANIFEST).write_text(json.dumps(digests, indent=2) + "\n", encoding="utf-8")


def approved(folder: Path) -> list[Path]:
    """Return only files matching the manifest. A missing manifest approves nothing."""
    manifest = folder / MANIFEST
    known = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    accepted = []
    for path in sorted(folder.glob("*.md")):
        if known.get(path.name) == digest(path):
            accepted.append(path)
        else:
            print(f"Quarantined unapproved FAQ file: {path.name}")
    return accepted


if __name__ == "__main__":
    approve(Path(__file__).resolve().parents[1] / "data" / "faq")
    print("Approved the current FAQ files. Review the manifest diff before committing it.")
