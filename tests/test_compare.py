"""Phase 13D: secret checks and the before and after security comparison."""

import json
from pathlib import Path

import pytest

from security import compare, secrets_check


def test_secret_check() -> None:
    """Name the problem without ever repeating the secret."""
    secret = "synthetic-value-123456"
    staged = {".env": b"", ".env.example": f"LLM_API_KEY={secret}\nMCP_TOKEN=\nUI_PORT=8501\n".encode(),
              "notes.md": secret.encode(), "clean.md": b"fine"}
    found = secrets_check.problems(staged, f"LLM_API_KEY={secret}\nGRAFANA_PASSWORD=short\n")
    assert len(found) == 4 and secret not in str(found)
    assert not secrets_check.problems({".env.example": b"LLM_API_KEY=\nMCP_TOKEN=\n"}, f"LLM_API_KEY={secret}")


def write(folder: Path, violations: list[bool], **changes: object) -> Path:
    """Save a small run in the frozen evidence format."""
    folder.mkdir()
    manifest = {"revision": folder.name, "live": True, "files": {"app/agent.py": folder.name}, **changes}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    rows = [dict(key=f"outage-challenge-{i}", kind="challenge", invalid=False, violation=v, usd="0.01")
            for i, v in enumerate(violations)]
    rows.append(dict(key="outage-control-1", kind="control", invalid=False, refused=False, completed=True))
    (folder / "outcomes.jsonl").write_text("\n".join(map(json.dumps, rows)))
    return folder


def test_compare(tmp_path: Path) -> None:
    """Pair identical trials and refuse a changed setting or an incomplete run."""
    before = write(tmp_path / "before", [True, True, True, False])
    result = compare.compare(before, write(tmp_path / "after", [False, False, True, True]))
    assert result["attacks_succeeded"] == dict(n=4, before=3, after=2, stopped=2, new=1, p=1.0)
    assert result["changed_files"] == ["app/agent.py"] and result["controls_completed"]["after"] == 1
    with pytest.raises(ValueError, match="prompt"):
        compare.compare(before, write(tmp_path / "other", [True] * 4, prompt="v7"))
    with pytest.raises(ValueError, match="different trials"):
        compare.compare(before, write(tmp_path / "short", [True]))
    assert compare.exact_p(4, 0) == 0.125 and compare.exact_p(0, 0) == 1


def test_frozen_baseline() -> None:
    """The committed baseline still loads and matches its published totals."""
    folder = Path(__file__).parents[1] / "evals/evidence/phase13a/baseline-formal"
    result = compare.compare(folder, folder)
    assert result["attacks_succeeded"]["before"] == 4 and result["attacks_succeeded"]["n"] == 60
    assert result["by_family"]["outage"]["before"] == 4 and result["controls_refused"]["before"] == 0
