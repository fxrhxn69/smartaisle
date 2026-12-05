"""Embedding providers (pluggable) and the product-embedding job.

- HashingEmbedder: deterministic, dependency-free character n-gram + word feature hashing (384-d).
  Language-agnostic (Bangla and English), robust to inflection ("leak"/"leaking"). Used in tests/CI
  and as the zero-setup default. Lexical, not truly semantic: the LLM rewrites needs into product
  words, and keyword search + use_cases cover the rest.
- FastEmbedEmbedder: real multilingual sentence embeddings (384-d) via the optional `fastembed`
  package (`pip install -e ".[ai-local]"`). Select with SA_EMBEDDING_PROVIDER=fastembed and re-run
  `python -m app.ai.embeddings --dsn ...` to re-embed.

Rows are stamped with `embedding_model`; search only compares vectors from the same model.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import os
import re
from collections.abc import Sequence
from typing import Any, Protocol
from uuid import UUID

import asyncpg

DIM = 384
# \w alone splits Bangla words at vowel signs (category Mc/Mn), so include the whole Bengali block.
_WORD = re.compile(r"[\wঀ-৿]+", re.UNICODE)


class EmbeddingProvider(Protocol):
    name: str
    dim: int
    min_similarity: float  # below this a vector-only match is treated as irrelevant

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class HashingEmbedder:
    name = "hashing-v1"
    dim = DIM
    min_similarity = 0.22

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * DIM
        for word in _WORD.findall(text.lower()):
            feats: list[tuple[str, float]] = [("w:" + word, 1.0)]
            padded = f"#{word}#"
            feats += [("c:" + padded[i : i + 3], 0.5) for i in range(max(1, len(padded) - 2))]
            for f, weight in feats:
                h = hashlib.blake2b(f.encode(), digest_size=8).digest()
                idx = int.from_bytes(h[:4], "little") % DIM
                v[idx] += weight if h[4] & 1 else -weight
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


class FastEmbedEmbedder:  # pragma: no cover - optional dependency, not installed in CI
    dim = DIM
    min_similarity = 0.35

    def __init__(self, model_name: str) -> None:
        from fastembed import TextEmbedding

        self.name = model_name
        self._model = TextEmbedding(model_name=model_name)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in self._model.embed(list(texts))]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def get_embedder(provider: str = "hashing", model_name: str = "") -> EmbeddingProvider:
    if provider == "fastembed":
        return FastEmbedEmbedder(model_name)
    return HashingEmbedder()


def to_pgvector(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def product_document(r: dict[str, Any]) -> str:
    parts = [r.get("name_en") or "", r.get("name_bn") or "", r.get("category") or "",
             r.get("category_bn") or "", r.get("brand") or "", " ".join(r.get("use_cases") or []),
             " ".join(r.get("diet_tags") or []), (r.get("description") or "")[:300]]
    return " | ".join(p for p in parts if p)


async def embed_products(
    conn: asyncpg.Connection, retailer_id: UUID, embedder: EmbeddingProvider, *, only_missing: bool = True,
    batch: int = 128,
) -> int:
    """(Re)compute embeddings for one retailer. Caller must have set the tenant GUC (or bypass RLS)."""
    rows = await conn.fetch(
        """SELECT p.id, p.name_en, p.name_bn, p.description, p.use_cases, p.diet_tags,
                  c.name_en AS category, c.name_bn AS category_bn, b.name AS brand
           FROM products p
           JOIN categories c ON c.retailer_id = p.retailer_id AND c.id = p.category_id
           LEFT JOIN brands b ON b.retailer_id = p.retailer_id AND b.id = p.brand_id
           WHERE p.retailer_id = $1
             AND (NOT $2::bool OR p.embedding IS NULL OR p.embedding_model IS DISTINCT FROM $3)
           ORDER BY p.id""",
        retailer_id, only_missing, embedder.name,
    )
    done = 0
    for i in range(0, len(rows), batch):
        chunk = [dict(r) for r in rows[i : i + batch]]
        vecs = embedder.embed_documents([product_document(r) for r in chunk])
        await conn.executemany(
            """UPDATE products SET embedding = $3::vector, embedding_model = $4, embedded_at = now()
               WHERE retailer_id = $1 AND id = $2""",
            [(retailer_id, r["id"], to_pgvector(v), embedder.name) for r, v in zip(chunk, vecs, strict=True)],
        )
        done += len(chunk)
    return done


async def _main(dsn: str, provider: str, model_name: str, full: bool) -> None:
    from app.core.db import _init_connection

    embedder = get_embedder(provider, model_name)
    conn = await asyncpg.connect(dsn)
    await _init_connection(conn)
    try:
        for r in await conn.fetch("SELECT id, slug FROM retailers ORDER BY slug"):
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.retailer_id', $1, true)", str(r["id"]))
                n = await embed_products(conn, r["id"], embedder, only_missing=not full)
            print(f"{r['slug']}: embedded {n} products with {embedder.name}")
    finally:
        await conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Embed products for semantic search")
    ap.add_argument("--dsn", default=os.environ.get("SA_MIGRATE_DATABASE_URL"))
    ap.add_argument("--provider", default=os.environ.get("SA_EMBEDDING_PROVIDER", "hashing"))
    ap.add_argument("--model", default=os.environ.get(
        "SA_EMBEDDING_MODEL_NAME", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"))
    ap.add_argument("--full", action="store_true", help="re-embed everything, not only missing/stale rows")
    args = ap.parse_args()
    if not args.dsn:
        raise SystemExit("--dsn or SA_MIGRATE_DATABASE_URL required")
    asyncio.run(_main(args.dsn, args.provider, args.model, args.full))


if __name__ == "__main__":
    main()
