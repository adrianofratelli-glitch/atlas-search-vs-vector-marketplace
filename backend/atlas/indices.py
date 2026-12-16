"""Estatísticas das coleções e introspecção de índices de busca ($listSearchIndexes, cache e prontidão)."""

from __future__ import annotations

import time

from . import conexao

# ── Collection stats ─────────────────────────────────────────────────────────
def get_stats() -> tuple[dict, bool]:
    """Returns (counts, degraded). degraded=True means the cluster itself was
    unreachable (not just an empty collection) — the caller uses this instead
    of relying on an HTTP failure, since this endpoint always returns 200."""
    names = ["produtos", "produtos_vector", "avaliacoes"]
    out, degraded = dict.fromkeys(names, 0), False
    for c in names:
        try:
            out[c] = conexao.db[c].estimated_document_count()
        except Exception:
            conexao.logger.warning("estimated_document_count failed collection=%s", c, exc_info=True)
            out[c] = 0
            degraded = True
            break  # cluster unreachable: don't wait the selection timeout 3x
    return out, degraded


# ── Search-index introspection ($listSearchIndexes) ─────────────────────────
# The demo adapts to whatever indexes exist on the cluster: filters move inside
# $search only if the field types support it, and the hybrid tabs go native
# ($rankFusion) only if produtos_vector also has a lexical search index.
_INDEX_CACHE_TTL = 60
# Re-read window for a negative answer or an empty result: short enough to
# notice an index that just became READY (or was dropped), long enough that a
# burst of legitimately empty searches does not hit $listSearchIndexes each time.
_INDEX_RECHECK_TTL = 5
_index_cache = {}  # collection -> {"ts": float, "indexes": list}

def _index_listing(collection: str, max_age: float = _INDEX_CACHE_TTL) -> list | None:
    """$listSearchIndexes cached for up to max_age seconds (60 by default).
    None = the listing itself failed (cluster down, server without the stage):
    callers must not read that as "no indexes"."""
    now = time.time()
    hit = _index_cache.get(collection)
    if hit and now - hit["ts"] < max_age:
        return hit["indexes"] if hit.get("ok", True) else None
    try:
        idx, ok = list(conexao.db[collection].aggregate([{"$listSearchIndexes": {}}], maxTimeMS=5000)), True
    except Exception:
        conexao.logger.exception("listSearchIndexes failed collection=%s", collection)
        idx, ok = [], False
    _index_cache[collection] = {"ts": now, "indexes": idx, "ok": ok}
    return idx if ok else None


def get_search_indexes(collection: str) -> list:
    return _index_listing(collection) or []


# Stages that read a search index. Their index name defaults to "default".
_SEARCH_STAGES = ("$search", "$searchMeta", "$vectorSearch")
INDEX_UNAVAILABLE = "Índice de busca indisponível"


def search_indexes_used(pipeline: list) -> list:
    """Names of the search indexes a pipeline reads, including the
    sub-pipelines of $rankFusion / $scoreFusion (pure; no I/O)."""
    names = []
    for stage in pipeline or []:
        if not isinstance(stage, dict):
            continue
        for op, spec in stage.items():
            if not isinstance(spec, dict):
                continue
            if op in _SEARCH_STAGES:
                names.append(spec.get("index") or "default")
            elif op in ("$rankFusion", "$scoreFusion"):
                for sub in ((spec.get("input") or {}).get("pipelines") or {}).values():
                    names.extend(search_indexes_used(sub))
    return list(dict.fromkeys(names))


def index_unavailable_reason(collection: str, names: list, listing: list) -> str | None:
    """Readable reason when any named index is absent or not queryable (pure)."""
    by_name = {ix.get("name"): ix for ix in listing}
    problems = []
    for name in names:
        ix = by_name.get(name)
        if ix is None:
            problems.append(f"{name} não existe em {collection}")
        elif not ix.get("queryable"):
            problems.append(f"{name} está {ix.get('status', 'UNKNOWN')} e ainda não é consultável")
    if not problems:
        return None
    return (f"{INDEX_UNAVAILABLE}: " + "; ".join(problems) + ". Sem índice pronto o Atlas "
            "devolve lista vazia sem erro; acompanhe em /stats ou scripts/setup_search_indexes.py --status.")


def check_search_indexes(collection: str, pipeline: list,
                         max_age: float = _INDEX_CACHE_TTL) -> str | None:
    """None when every search index the pipeline reads is queryable, or when
    the state is unknown (listing failed: let the query run and report its own
    error). A negative answer older than _INDEX_RECHECK_TTL is re-read once, so
    an index that just became READY is not blocked for the rest of the TTL."""
    names = search_indexes_used(pipeline)
    if not names:
        return None
    listing = _index_listing(collection, max_age=max_age)
    if listing is None:
        return None
    reason = index_unavailable_reason(collection, names, listing)
    if reason and max_age > _INDEX_RECHECK_TTL:
        listing = _index_listing(collection, max_age=_INDEX_RECHECK_TTL)
        reason = index_unavailable_reason(collection, names, listing) if listing is not None else None
    return reason


def invalidate_index_cache(collection: str | None = None) -> None:
    """Drop the cached $listSearchIndexes result so the next read reflects the
    real index state instead of waiting out the TTL. Called when a query fails
    with an index-not-found error — the strongest live signal that an index is
    being rebuilt/dropped and the cached view (used for "same corpus" badges
    and native $rankFusion eligibility) is stale."""
    if collection is None:
        _index_cache.clear()
    else:
        _index_cache.pop(collection, None)


def get_index_status() -> list:
    """Real status of every search/vector index (READY, BUILDING, …)."""
    out = []
    for coll in ["produtos", "produtos_vector"]:
        for ix in get_search_indexes(coll):
            out.append({
                "name": ix.get("name"),
                "collection": coll,
                "type": "Vector Search" if ix.get("type") == "vectorSearch" else "Atlas Search",
                "status": ix.get("status", "UNKNOWN"),
                "queryable": bool(ix.get("queryable")),
            })
    return out


def _field_types(index_doc: dict, path: str) -> set:
    """Set of mapping types declared for a field in a lexical search index."""
    fields = (index_doc.get("latestDefinition") or {}).get("mappings", {}).get("fields", {})
    spec = fields.get(path)
    if spec is None:
        return set()
    specs = spec if isinstance(spec, list) else [spec]
    return {s.get("type") for s in specs if isinstance(s, dict)}


def search_filter_caps() -> dict:
    """Which filters produtos_search can run INSIDE $search (compound.filter)."""
    for ix in get_search_indexes("produtos"):
        if ix.get("name") == "produtos_search":
            return {
                "preco_range": "number" in _field_types(ix, "preco"),
                "categoria_in": "token" in _field_types(ix, "categoria"),
                "em_estoque_eq": "boolean" in _field_types(ix, "em_estoque"),
            }
    return {"preco_range": False, "categoria_in": False, "em_estoque_eq": False}


def vector_collection_search_index() -> str | None:
    """Name of a LEXICAL search index on produtos_vector, if one exists.
    Required for same-corpus hybrid and for native $rankFusion (both
    sub-pipelines must run against the same collection)."""
    for ix in get_search_indexes("produtos_vector"):
        if ix.get("type") != "vectorSearch" and ix.get("queryable"):
            return ix.get("name")
    return None
