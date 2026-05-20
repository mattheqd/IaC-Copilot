"""Lookup helper used by the ``retrieve_docs`` graph node.

Tries FAISS first (semantic search). Falls back to a dumb-but-honest keyword
score so the agent still runs offline.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .ingest import INDEX_DIR, Doc, load_markdown_docs

_STOPWORDS = {
    "the", "a", "an", "and", "or", "to", "of", "in", "is", "it",
    "for", "with", "on", "this", "that", "i", "you", "my", "we",
    "deploy", "create", "make", "please", "app", "application",
}


@dataclass
class Retrieved:
    source: str
    content: str
    score: float

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "content": self.content,
            "score": round(self.score, 4),
        }


class Retriever:
    """Thin wrapper that picks the best backend available at runtime."""

    def __init__(self, top_k: int = 4) -> None:
        self.top_k = top_k
        self._vstore = self._try_load_faiss()
        self._docs: list[Doc] = load_markdown_docs()

    def _try_load_faiss(self):
        if not os.getenv("OPENAI_API_KEY"):
            return None
        if not Path(INDEX_DIR).exists():
            return None
        try:
            from langchain_openai import OpenAIEmbeddings
            from langchain_community.vectorstores import FAISS
        except Exception:
            return None
        try:
            emb = OpenAIEmbeddings(
                model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
            )
            return FAISS.load_local(
                str(INDEX_DIR), emb, allow_dangerous_deserialization=True
            )
        except Exception:
            return None

    def search(self, query: str) -> list[Retrieved]:
        if self._vstore is not None:
            try:
                results = self._vstore.similarity_search_with_score(query, k=self.top_k)
                return [
                    Retrieved(
                        source=doc.metadata.get("source", "unknown"),
                        content=doc.page_content,
                        score=float(score),
                    )
                    for doc, score in results
                ]
            except Exception:
                pass
        return self._keyword_search(query)

    def _keyword_search(self, query: str) -> list[Retrieved]:
        tokens = [
            t for t in re.findall(r"[a-zA-Z0-9_-]+", query.lower())
            if t and t not in _STOPWORDS
        ]
        if not tokens:
            tokens = [query.lower()]

        scored: list[Retrieved] = []
        for d in self._docs:
            text = d.content.lower()
            score = sum(text.count(tok) for tok in tokens)
            if score > 0:
                scored.append(
                    Retrieved(source=d.source, content=d.content[:1200], score=float(score))
                )
        scored.sort(key=lambda r: r.score, reverse=True)
        if not scored and self._docs:
            scored = [
                Retrieved(source=d.source, content=d.content[:1200], score=0.0)
                for d in self._docs[: self.top_k]
            ]
        return scored[: self.top_k]
