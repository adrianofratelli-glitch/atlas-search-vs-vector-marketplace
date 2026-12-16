"""Atlas Search da aba 1: pontuação por sinal de negócio, filtros, pipeline e facetas."""

from __future__ import annotations

import time

from . import conexao, indices

# ── Atlas Search (tab 1) ─────────────────────────────────────────────────────
# BUSINESS-SIGNAL scoring: multiply text relevance by the product rating
# (avaliacao_media). Well-rated products rank higher — e-commerce relevance
# tuning driven by a business rule, not text relevance alone.
def _business_score() -> dict:
    return {"function": {
        "multiply": [
            {"score": "relevance"},
            {"path": {"value": "avaliacao_media", "undefined": 3.0}},
        ]
    }}


def build_search_op(query: str, with_synonyms: bool = False, boost_business: bool = True) -> dict:
    if with_synonyms:
        return {"text": {"query": query, "path": ["nome", "descricao"],
                         "synonyms": "sinonimos_produtos"}}
    nome_score = _business_score() if boost_business else {"boost": {"value": 2}}
    return {
        "compound": {
            "should": [
                {"autocomplete": {"query": query, "path": "nome",
                                  "fuzzy": {"maxEdits": 1}, "score": nome_score}},
                {"text": {"query": query, "path": "descricao", "fuzzy": {"maxEdits": 1}}},
            ],
            "minimumShouldMatch": 1,
        }
    }


def build_filters(categorias, preco_min, preco_max, only_stock, caps: dict):
    """Split the filters between compound.filter (index-level, inside $search)
    and a post-$search $match, based on what the index supports.
    Index-level filters keep $$SEARCH_META.count truthful."""
    search_filters, mql_filter = [], {}

    if caps.get("preco_range"):
        search_filters.append({"range": {"path": "preco", "gte": preco_min, "lte": preco_max}})
    else:
        mql_filter["preco"] = {"$gte": preco_min, "$lte": preco_max}

    if only_stock:
        if caps.get("em_estoque_eq"):
            search_filters.append({"equals": {"path": "em_estoque", "value": True}})
        else:
            mql_filter["em_estoque"] = True

    if categorias:
        if caps.get("categoria_in"):
            search_filters.append({"in": {"path": "categoria", "value": categorias}})
        else:
            mql_filter["categoria"] = {"$in": categorias}

    return search_filters, mql_filter


def _apply_search_filters(search_op: dict, search_filters: list) -> dict:
    """Attach compound.filter clauses to a search operator (wrapping non-compound
    operators, e.g. the synonyms `text`, in a compound.must)."""
    if not search_filters:
        return search_op
    if "compound" in search_op:
        op = {"compound": {**search_op["compound"], "filter": search_filters}}
    else:
        op = {"compound": {"must": [search_op], "filter": search_filters}}
    return op


def build_search_pipeline(search_op: dict, mql_filter: dict) -> list:
    pipeline = [
        {"$search": {
            "index": "produtos_search",
            **search_op,
            "count": {"type": "total"},
            "highlight": {"path": ["nome", "descricao"], "maxCharsToExamine": 500, "maxNumPassages": 1},
            "scoreDetails": True,   # transparency: WHY this product ranked where it did
        }},
    ]
    if mql_filter:
        pipeline.append({"$match": mql_filter})
    pipeline += [
        {"$limit": 50},
        {"$addFields": {"_total_matches": "$$SEARCH_META.count.total"}},
        {"$project": {
            "_id": 0,
            "nome": 1, "marca": 1, "categoria": 1, "subcategoria": 1,
            "preco": 1, "preco_original": 1, "desconto_pct": 1,
            "avaliacao_media": 1, "total_avaliacoes": 1,
            "em_estoque": 1, "score": {"$meta": "searchScore"},
            "highlights": {"$meta": "searchHighlights"},
            "scoreDetails": {"$meta": "searchScoreDetails"},
            "_total_matches": 1,
        }},
    ]
    return pipeline


def atlas_search(query: str, categorias=None, preco_min=0, preco_max=15000,
                 only_stock=True, with_synonyms=False) -> dict:
    caps = indices.search_filter_caps()
    search_filters, mql_filter = build_filters(categorias, preco_min, preco_max, only_stock, caps)

    search_op = _apply_search_filters(build_search_op(query, with_synonyms), search_filters)
    pipeline  = build_search_pipeline(search_op, mql_filter)

    t0 = time.time()
    results, err = conexao.safe_aggregate("produtos", pipeline)
    elapsed = (time.time() - t0) * 1000

    synonyms_fallback = False
    if err == "synonym-analyzer" and with_synonyms:
        synonyms_fallback = True
        search_op = _apply_search_filters(build_search_op(query, False), search_filters)
        pipeline  = build_search_pipeline(search_op, mql_filter)
        t0 = time.time()
        results, err = conexao.safe_aggregate("produtos", pipeline)
        elapsed = (time.time() - t0) * 1000

    if err:
        return {"error": err, "results": [], "pipeline": pipeline}

    total = results[0].get("_total_matches") if results else 0
    return {
        "results": results or [],
        "total_matches": total,
        # True → count reflects the filters (they ran inside $search).
        # False → count is pre-filter (post-$match fallback); UI flags it.
        "filters_in_search": not mql_filter,
        "elapsed_ms": round(elapsed),
        "synonyms_fallback": synonyms_fallback,
        "pipeline": pipeline,
    }


# ── $searchMeta facets ───────────────────────────────────────────────────────
def search_facets(query: str, with_synonyms=False) -> dict:
    search_op = build_search_op(query, with_synonyms)
    meta_pipeline = [{"$searchMeta": {
        "index": "produtos_search",
        "facet": {
            "operator": search_op,
            "facets": {
                "categorias":   {"type": "string", "path": "categoria", "numBuckets": 10},
                "faixas_preco": {"type": "number", "path": "preco",
                                 "boundaries": [0, 100, 500, 1000, 3000, 5000, 10000, 15000]},
            },
        },
    }}]
    meta, err = conexao.safe_aggregate("produtos", meta_pipeline)
    if err or not meta:
        return {"error": err, "categorias": [], "faixas_preco": []}
    data = meta[0]
    return {
        "total": data.get("count", {}).get("lowerBound", 0),
        "categorias":   data.get("facet", {}).get("categorias", {}).get("buckets", []),
        "faixas_preco": data.get("facet", {}).get("faixas_preco", {}).get("buckets", []),
    }
