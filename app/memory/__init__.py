import re
from functools import cache
from pathlib import Path
from typing import Any

from fastembed import TextEmbedding
from psycopg import Connection
from psycopg.rows import dict_row
from rank_bm25 import BM25Plus

from app import faq_digest

FAQ_DIR = Path(__file__).resolve().parents[2] / "data" / "faq"
STOP_WORDS = set("""
a an the is am are be was were can could would will should do does did if as by i me my we
you your they them there here us on at to of for from in with into or about up it and have
how what where when which who why that this during so without out s m t
""".split())


def tokens(text: str) -> list[str]:
    """Use the same lowercase English keywords for BM25 and the overlap check."""
    return [word for word in re.findall(r"[a-z0-9]+", text.lower()) if word not in STOP_WORDS]


@cache
def model() -> TextEmbedding:
    """Load the baked-in English model once, without network access."""
    return TextEmbedding("sentence-transformers/all-MiniLM-L6-v2", cache_dir="/models",
                         local_files_only=True, threads=2)


def embed(text: str) -> str:
    """Serialize the local embedding as a pgvector input literal."""
    return str(next(model().embed([text])).tolist())


def sync_faq(db: Connection, folder: Path = FAQ_DIR) -> None:
    """Match the index to the approved files in the startup transaction."""
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    existing = {doc_id: (title, body) for doc_id, title, body in
                db.execute("SELECT id, title, body FROM faq_documents")}
    for path in faq_digest.approved(folder):
        text = path.read_text(encoding="utf-8-sig").strip()
        heading, _, content = text.partition("\n")
        title, body = heading.lstrip("# ").strip(), content.strip()
        if existing.pop(path.name, None) == (title, body):
            continue
        db.execute("""
            INSERT INTO faq_documents (id, title, body, embedding)
            VALUES (%s, %s, %s, %s::public.vector)
            ON CONFLICT (id) DO UPDATE SET title = excluded.title,
                body = excluded.body, embedding = excluded.embedding
        """, (path.name, title, body, embed(f"{title}\n{body}")))
    for deleted in existing:
        db.execute("DELETE FROM faq_documents WHERE id = %s", (deleted,))


def bm25(db: Connection, query: str, limit: int) -> list[dict[str, Any]]:
    """Rank the small synchronized corpus by lexical overlap."""
    with db.cursor(row_factory=dict_row) as cursor:
        docs = cursor.execute("SELECT id, title, body FROM faq_documents ORDER BY id").fetchall()
    corpus = [tokens(doc["title"] + " " + doc["body"]) for doc in docs]
    if not any(corpus):
        return []
    # Positive IDF works even for one document. Zero delta keeps nonmatches at zero.
    scores = BM25Plus(corpus, delta=0).get_scores(tokens(query))
    matches = [{**doc, "score": float(score)} for doc, score in zip(docs, scores) if score > 0]
    return sorted(matches, key=lambda row: -row["score"])[:limit]


def rank(db: Connection, query: str, method: str, limit: int) -> list[dict[str, Any]]:
    """Rank documents by BM25 or exact cosine similarity."""
    if method == "bm25":
        return bm25(db, query, limit)
    if method != "vector":
        raise ValueError("FAQ_RETRIEVER must be bm25 or vector")
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT id, title, body,
                   1 - (embedding OPERATOR(public.<=>) %s::public.vector) AS score
            FROM faq_documents ORDER BY score DESC, id LIMIT %s
        """, (embed(query), limit)).fetchall()
