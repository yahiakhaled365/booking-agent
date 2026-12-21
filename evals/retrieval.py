import json
from pathlib import Path
from typing import Any

import yaml
from psycopg import Connection

from app.db import connect
from app.memory import rank, tokens
from app.tools.operations import FAQ_THRESHOLDS

ROOT = Path(__file__).parent


def evaluate(db: Connection, method: str, queries: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure ranking before applying any no-match cutoff."""
    misses = {k: [] for k in (1, 3, 5)}
    unknown = []
    answered = []
    for item in queries:
        query = item["query"]
        hits = rank(db, query, method, 5)
        ids = [hit["id"] for hit in hits]
        top = hits[0]["score"] if hits else 0.0
        row = {**item, "top_score": top, "ids": ids}
        if item["expected"] is None:
            unknown.append(row)
            continue
        answered.append(row)
        for k in misses:
            if item["expected"] not in ids[:k]:
                misses[k].append(query)
    total = len(answered)
    recall = {f"recall@{k}": (total - len(missed)) / total for k, missed in misses.items()}
    threshold = FAQ_THRESHOLDS[method]
    hits = sum(row["expected"] in row["ids"][:3] and row["top_score"] >= threshold
               for row in answered)
    return {"recall": recall, "threshold": threshold, "filtered_recall@3": hits / total,
            "misses": misses, "unanswerable": unknown, "answerable": answered}


def main() -> None:
    """Validate labels, compare the two retrievers and save the full rankings."""
    queries = yaml.safe_load((ROOT / "retrieval_queries.yaml").read_text(encoding="utf-8"))
    results = {}
    with connect() as db:
        docs = dict(db.execute("SELECT id, title || ' ' || body FROM faq_documents"))
        assert len(queries) == 40 and sum(q["expected"] is None for q in queries) == 5
        labelled = [q for q in queries if q["expected"] is not None]
        paraphrases = sum(not set(tokens(q["query"])).intersection(tokens(docs[q["expected"]]))
                          for q in labelled)
        assert paraphrases >= 15, paraphrases
        print("Queries without shared keywords:", paraphrases)
        for method in ("bm25", "vector"):
            result = evaluate(db, method, queries)
            results[method] = result
            print(method, result["recall"])
            print("Threshold", result["threshold"], "Filtered recall@3", result["filtered_recall@3"])
            for k, missed in result["misses"].items():
                print(f"Misses @{k}", missed)
            for row in result["unanswerable"]:
                print(row["query"], row["top_score"], row["ids"][:1])
    path = ROOT / "results" / "retrieval.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
