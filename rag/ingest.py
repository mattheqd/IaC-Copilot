"""Load the local markdown knowledge base into memory.

Optionally builds a FAISS vector index if ``OPENAI_API_KEY`` is set and the
``faiss``/``langchain-openai`` packages are importable. Otherwise we fall back
to in-memory documents that the retriever can keyword-search.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DOCS_DIR = Path(__file__).parent / "docs"
INDEX_DIR = Path(__file__).parent / ".vectorstore"


@dataclass
class Doc:
    source: str
    content: str


def load_markdown_docs(docs_dir: Path = DOCS_DIR) -> list[Doc]:
    """Read every ``*.md`` file in ``docs_dir`` into a list of ``Doc`` objects."""
    docs: list[Doc] = []
    if not docs_dir.exists():
        return docs
    for path in sorted(docs_dir.glob("*.md")):
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        docs.append(Doc(source=path.name, content=content))
    return docs


def _chunk(text: str, size: int = 800, overlap: int = 100) -> list[str]:
    """Very small character-based chunker — good enough for tiny markdown files."""
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunks.append(text[start:end])
        if end == len(text):
            break
        start = end - overlap
    return chunks


def build_faiss_index(force: bool = False) -> bool:
    """Build (or rebuild) a FAISS vector store on disk.

    Returns True on success, False if FAISS/OpenAI aren't available.
    """
    if not os.getenv("OPENAI_API_KEY"):
        return False
    try:
        from langchain_openai import OpenAIEmbeddings
        from langchain_community.vectorstores import FAISS
        from langchain_core.documents import Document
    except Exception:
        return False

    if INDEX_DIR.exists() and not force:
        return True

    raw_docs = load_markdown_docs()
    if not raw_docs:
        return False

    lc_docs: list[Document] = []
    for d in raw_docs:
        for chunk in _chunk(d.content):
            lc_docs.append(Document(page_content=chunk, metadata={"source": d.source}))

    embeddings = OpenAIEmbeddings(
        model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
    )
    store = FAISS.from_documents(lc_docs, embeddings)
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    store.save_local(str(INDEX_DIR))
    return True


if __name__ == "__main__":
    ok = build_faiss_index(force=True)
    if ok:
        print(f"Built FAISS index at {INDEX_DIR}")
    else:
        print("FAISS index not built. Set OPENAI_API_KEY and install faiss-cpu / langchain-openai.")
        print(f"Loaded {len(load_markdown_docs())} markdown docs for keyword fallback.")
