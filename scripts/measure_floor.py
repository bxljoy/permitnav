#!/usr/bin/env python3
"""Which questions the relevance floor (BGE_M3_FLOOR) declines, on evals/floor.draft.jsonl.

Usage: uv run --extra embed python scripts/measure_floor.py [file.jsonl]

Needs DATABASE_URL on an eval corpus and bge-m3, and no API key: the Swedish translations are
the file's own, written by hand, where the service asks a model. It says which questions would
be declined before the answer model is asked, not what that model would do with the others.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

from permitnav import db
from permitnav.answering.answerer import BGE_M3_FLOOR, AnswerConfig
from permitnav.embedding.bge_m3 import BgeM3Embedder
from permitnav.retrieval.retriever import Retriever
from permitnav.retrieval.terms import with_terms
from permitnav.service import default_retrieval_config

AS_OF = date(2026, 12, 12)  # in the corpus of eval-corpus-2026-12-13


class Written:
    def __init__(self, translations: dict[str, str]) -> None:
        self._translations = translations

    def translate(self, question: str) -> str:
        return self._translations[question]


def main() -> None:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "evals/floor.draft.jsonl")
    items = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    translator = Written({with_terms(i["question"]): i["swedish"] for i in items})
    declined = {(scope, rule): 0 for scope in (True, False) for rule in ("own", "higher")}
    with db.connect() as conn:
        retriever = Retriever(conn, BgeM3Embedder(), default_retrieval_config(), translator)
        for item in items:
            hits = retriever.search(item["question"], AS_OF, k=AnswerConfig(model="").k)
            own = max((h.score for h in hits), default=0.0)
            higher = max([own, *(h.translated_score or 0.0 for h in hits)])
            for rule, score in (("own", own), ("higher", higher)):
                declined[item["in_scope"], rule] += score < BGE_M3_FLOOR
            scope = "in " if item["in_scope"] else "out"
            print(f"{scope} {item['form']:5} {own:.3f} {higher:.3f}  {item['question']}")
    for in_scope, label in ((True, "in scope"), (False, "unrelated")):
        n = sum(i["in_scope"] is in_scope for i in items)
        own, higher = declined[in_scope, "own"], declined[in_scope, "higher"]
        print(f"{label}: {n}; declined by the question's own score {own}, by the higher {higher}")


if __name__ == "__main__":
    main()
