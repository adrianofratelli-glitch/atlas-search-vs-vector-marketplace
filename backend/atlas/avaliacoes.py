"""Produto e avaliações para o RAG (cache do subconjunto avaliado, fallback)."""

from __future__ import annotations

import time

from . import conexao

# ── Product reviews (for RAG) ────────────────────────────────────────────────
# Only a small subset of products has reviews. Cache that subset (catalog by id
# + id set) with a TTL, so review lookups always land on a product that HAS
# reviews — the demo never hits an empty "0 reviews" state — and a data reload
# doesn't require restarting the backend.
_REVIEWED_TTL = 600
_reviewed_cache = {"ts": 0.0, "by_id": None}

def _get_reviewed():
    """dict produto_id -> product doc, for every product that has reviews."""
    now = time.time()
    if _reviewed_cache["by_id"] is not None and now - _reviewed_cache["ts"] < _REVIEWED_TTL:
        return _reviewed_cache["by_id"]
    try:
        # distinct uses the produto_id index (~0.2s) instead of a $group scan
        id_list = conexao.db["avaliacoes"].distinct("produto_id", maxTimeMS=conexao.QUERY_TIMEOUT_MS)
    except Exception:
        # Do NOT cache a failure as "no reviewed products": the caller must be
        # able to tell an unreachable cluster from an empty collection.
        conexao.logger.exception("distinct produto_id failed")
        return None
    prods, perr = conexao.safe_aggregate("produtos", [
        {"$match": {"produto_id": {"$in": id_list}}},
        {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "marca": 1,
                      "categoria": 1, "preco": 1, "avaliacao_media": 1, "total_avaliacoes": 1}},
    ])
    if perr:
        return None
    _reviewed_cache["by_id"] = {p["produto_id"]: p for p in (prods or [])}
    _reviewed_cache["ts"] = now
    return _reviewed_cache["by_id"]


# Fallback scan is O(n) over the reviewed catalog (Python sort, not indexed).
# Concurrent calls hitting the fallback for the SAME query (typical during an
# Atlas Search outage — many requests fall back at once) would otherwise each
# redo the full scan. Cache the winning produto_id per query for a short TTL.
_FALLBACK_TTL = 30
_fallback_cache = {}  # query(lower/stripped) -> {"ts": float, "produto_id": str}


def get_product_and_reviews(query: str, n_reviews: int = 8) -> dict:
    """Find the most relevant product THAT HAS reviews and fetch them (top by
    helpfulness). Relevance comes from a REAL Atlas Search query: we take the
    top-300 $search candidates and pick the best-ranked one that has reviews
    (only ~2% of the catalog is reviewed, so the pool must be generous).
    Falls back to an in-memory match over the reviewed catalog only if the
    search index is unavailable."""
    by_id = _get_reviewed()
    if by_id is None:
        return {"error": conexao.ATLAS_UNREACHABLE, "produto": None, "reviews": []}
    if not by_id:
        return {"error": "Nenhum produto com avaliações. Rode scripts/reset_demo.py para recriar o catálogo.",
                "produto": None, "reviews": []}

    search_pipeline = [
        {"$search": {"index": "produtos_search", "compound": {"should": [
            {"autocomplete": {"query": query, "path": "nome",
                              "fuzzy": {"maxEdits": 1}, "score": {"boost": {"value": 3}}}},
            {"text": {"query": query, "path": ["descricao", "marca"], "fuzzy": {"maxEdits": 1}}},
        ], "minimumShouldMatch": 1}}},
        {"$limit": 300},
        {"$project": {"_id": 0, "produto_id": 1, "score": {"$meta": "searchScore"}}},
    ]
    candidates, err = conexao.safe_aggregate("produtos", search_pipeline)

    produto, via = None, "atlas_search"
    if not err:
        for c in candidates or []:
            hit = by_id.get(c.get("produto_id"))
            if hit:
                produto = hit
                break

    if produto is None:
        # index unavailable or no reviewed product in the top 50 → keyword match
        # over the reviewed catalog (never leaves the user with 0 reviews)
        via = "catalog_fallback"
        q = query.lower().strip()
        now = time.time()
        cached = _fallback_cache.get(q)
        if cached and now - cached["ts"] < _FALLBACK_TTL and cached["produto_id"] in by_id:
            produto = by_id[cached["produto_id"]]
        else:
            catalog = list(by_id.values())
            tokens = [t for t in q.split() if len(t) > 2]
            def score(p):
                blob = f"{p.get('nome','')} {p.get('marca','')} {p.get('categoria','')}".lower()
                s = sum(1 for t in tokens if t in blob)
                if q in blob:
                    s += 3
                return s
            ranked = sorted(catalog, key=score, reverse=True)
            produto = ranked[0] if score(ranked[0]) > 0 else \
                max(catalog, key=lambda p: int(p.get("total_avaliacoes", 0) or 0))
            _fallback_cache[q] = {"ts": now, "produto_id": produto["produto_id"]}

    reviews_pipeline = [
        {"$match": {"produto_id": produto["produto_id"]}},
        {"$sort": {"util_count": -1}},
        {"$limit": n_reviews},
        {"$project": {"_id": 0, "nota": 1, "titulo": 1, "texto": 1, "util_count": 1,
                      "verificado": 1, "usuario": 1}},
    ]
    reviews, _ = conexao.safe_aggregate("avaliacoes", reviews_pipeline)
    return {"produto": produto, "reviews": reviews or [], "via": via,
            "pipeline": {"busca_produto": search_pipeline, "avaliacoes": reviews_pipeline}}
