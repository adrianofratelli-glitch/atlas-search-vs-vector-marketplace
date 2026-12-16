"""Máscara de PII do texto que vai à Voyage (ADR-004) e produtos similares ($vectorSearch)."""

from __future__ import annotations

from . import conexao, indices

# ── Text that leaves Atlas for Voyage (ADR-004) ──────────────────────────────
# $vectorSearch with autoEmbed embeds `query` server-side by calling Voyage AI,
# and $rerank sends it to the Voyage reranker: both are a third party. Every
# such text goes through the same PII mask the LLM path uses (llm_gateway.
# mask_pii) and the masked text is what the pipeline carries, so the MQL shown
# is what ran and what Voyage saw. The lexical $search keeps the raw query: it
# never leaves the cluster. Text without PII comes back byte-for-byte equal
# (pinned by tests/test_embed_pii_mask.py over every eval query).
PII_MASK_UNAVAILABLE = ("Máscara de PII indisponível: a consulta não foi enviada ao provedor de "
                        "embeddings (Voyage), então a busca vetorial não rodou.")


def embed_query_text(text: str) -> str | None:
    """PII-masked text for autoEmbed / $rerank. None when the mask itself
    failed: the caller skips the vector leg (fail-closed) instead of sending
    the raw text or embedding a placeholder."""
    from llm_gateway import MASK_FAILED, mask_pii  # lazy: keeps `import atlas` light

    masked = mask_pii(text)
    return None if masked == MASK_FAILED else masked


def _num_candidates(limit: int, multiplier: int = 10) -> int:
    """numCandidates for $vectorSearch, derived from `limit`.

    MongoDB's guidance for $vectorSearch is to oversample the candidate pool
    10x-20x the requested `limit`, then let HNSW/ANN narrow it down — too low
    a multiplier hurts recall, too high wastes latency. 10x is the default here
    (matches the previous hybrid_rrf/hybrid_native behavior); callers can pass
    a higher multiplier for an operation-specific reason (e.g. a smaller result
    set where the extra recall is cheap), but that choice should be measured,
    not guessed — leave a comment at the call site explaining why.
    """
    return max(1, limit) * multiplier


# ── Recommendations — Vector "more like this" with PRE-FILTERING ──────────────
def find_similar(produto_id: str = None, nome: str = None, same_category: bool = True) -> dict:
    """Semantically similar products (autoEmbed). Demonstrates VECTOR PRE-FILTERING:
    the filter (category / in-stock) runs INSIDE $vectorSearch — semantic plus
    structured filtering in a single operation, with no application-side post-filter."""
    # Find the base product via Atlas Search (indexed) — NOT via a $match on an
    # unindexed field, which would trigger a collection scan over millions of docs.
    # Prefer looking it up in produtos_vector itself: the categoria used in the
    # pre-filter then belongs to the SAME collection being filtered.
    lex_index = indices.vector_collection_search_index()
    base_coll = "produtos_vector" if lex_index else "produtos"
    base_index = lex_index or "produtos_search"
    if not lex_index:
        # Cross-collection heuristic: base product comes from `produtos` (20M
        # docs) but the $vectorSearch below runs on `produtos_vector` (a 500K
        # $sample) — different textual distributions, so relevance can degrade
        # silently. Logged for visibility, not corrected here (see audit #4).
        conexao.logger.info(
            "find_similar: no lexical index on produtos_vector — using cross-collection "
            "heuristic (base from produtos, vector search on produtos_vector) produto_id=%s nome=%s",
            produto_id, nome,
        )
    proj = {"$project": {"_id": 0, "nome": 1, "descricao": 1, "categoria": 1,
                         "preco": 1, "produto_id": 1}}
    if produto_id:
        base, err = conexao.safe_aggregate(base_coll, [
            {"$match": {"produto_id": produto_id}}, {"$limit": 1}, proj,
        ])
    else:
        # name match boosted, but description text also counts — "notebook"
        # finds a Dell XPS even when no product NAME contains the word
        base, err = conexao.safe_aggregate(base_coll, [
            {"$search": {"index": base_index, "compound": {"should": [
                {"autocomplete": {"query": nome, "path": "nome",
                                  "fuzzy": {"maxEdits": 1}, "score": {"boost": {"value": 3}}}},
                {"text": {"query": nome, "path": "descricao", "fuzzy": {"maxEdits": 1}}},
            ], "minimumShouldMatch": 1}}},
            {"$limit": 1}, proj,
        ])
    if err or not base:
        return {"error": err or "Produto não encontrado", "base": None, "similares": []}
    b = base[0]

    # The base description is catalog text, but it is still embedded by Voyage:
    # same mask as any other autoEmbed query (ADR-004).
    embed_text = embed_query_text(b.get("descricao", b["nome"]))
    if embed_text is None:
        return {"error": PII_MASK_UNAVAILABLE, "base": b, "similares": []}

    # Vector search on the meaning of the base product's description.
    # NATIVE PRE-FILTERING: the filter (category + in-stock) runs INSIDE
    # $vectorSearch — the index stores those fields as `filter`. Semantic plus
    # structured filtering in a single operation, with no application-side post-filter.
    vector_stage = {"$vectorSearch": {
        "index": "produtos_vector", "path": "descricao",
        "query": embed_text,
        # ~22x multiplier: recommendations run over a category pre-filter, so
        # extra oversampling compensates for candidates the filter discards.
        "numCandidates": _num_candidates(9, multiplier=22), "limit": 9,
    }}
    pre_filter = None
    if same_category:
        pre_filter = {"categoria": b.get("categoria"), "em_estoque": True}
        vector_stage["$vectorSearch"]["filter"] = pre_filter

    pipeline = [
        vector_stage,
        {"$project": {"_id": 0, "nome": 1, "marca": 1, "categoria": 1, "preco": 1,
                      "avaliacao_media": 1, "produto_id": 1, "score": {"$meta": "vectorSearchScore"}}},
    ]
    sim, err2 = conexao.safe_aggregate("produtos_vector", pipeline)
    if err2:
        return {"error": err2, "base": b, "similares": []}

    # exclude the base product by id (names collide in a generated catalog)
    similares = [s for s in (sim or []) if s.get("produto_id") != b.get("produto_id")][:8]
    return {"base": b, "similares": similares, "filtered": same_category,
            "pre_filter": pre_filter, "pipeline": pipeline}
