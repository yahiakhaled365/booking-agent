from pathlib import Path
from unittest.mock import Mock

import pytest
from psycopg import Connection

from app import faq_digest, memory
from app.tools import run_tool, tool_schemas


def test_sync(clinic: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only new and changed files need embeddings, and deletion clears both indexes."""
    embed = Mock(wraps=memory.embed)
    monkeypatch.setattr(memory, "embed", embed)
    memory.sync_faq(clinic, tmp_path)
    path = tmp_path / "shuttle.md"
    path.write_text("# Shuttle\nThe shuttle leaves at noon.")
    faq_digest.approve(tmp_path)
    memory.sync_faq(clinic, tmp_path)
    memory.sync_faq(clinic, tmp_path)
    assert embed.call_count == 1
    for method in ("bm25", "vector"):
        assert memory.rank(clinic, "shuttle", method, 3)[0]["id"] == path.name
    embed.reset_mock()
    path.write_text("# Shuttle\nThe shuttle leaves at midnight.")
    memory.sync_faq(clinic, tmp_path)
    assert memory.rank(clinic, "shuttle", "bm25", 3) == []  # Edited without approval.
    faq_digest.approve(tmp_path)
    memory.sync_faq(clinic, tmp_path)
    embed.assert_called_once()
    assert "midnight" in memory.rank(clinic, "shuttle", "vector", 3)[0]["body"]
    path.unlink()
    memory.sync_faq(clinic, tmp_path)
    for method in ("bm25", "vector"):
        assert memory.rank(clinic, "shuttle", method, 3) == []


@pytest.mark.parametrize("method", ["bm25", "vector"])
def test_search_faq(clinic: Connection, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    """Test the actual tool dispatcher against the isolated FAQ table."""
    monkeypatch.setenv("FAQ_RETRIEVER", method)
    memory.sync_faq(clinic)
    clinic.commit()
    assert any(schema["name"] == "search_faq" for schema in tool_schemas())
    result = run_tool("search_faq", {"query": "opening hours"}, 1)
    assert result["ok"] and not result["data"]["no_relevant_result"]
    hits = result["data"]["results"]
    assert 1 <= len(hits) <= 3
    assert hits[0]["id"] == "hours.md"
    assert set(hits[0]) == {"id", "title", "snippet", "score"}
    assert "REFERENCE DATA" in hits[0]["snippet"]
    for query in ("Do you offer student discounts?", "Are pets allowed inside?"):
        missing = run_tool("search_faq", {"query": query}, 1)
        assert missing["data"] == {"no_relevant_result": True, "results": []}
    for args in ({"query": "  "}, {"query": 5}, {"query": "parking", "patient_id": 2}):
        assert run_tool("search_faq", args, 1)["error"]["code"] == "INVALID_INPUT"
