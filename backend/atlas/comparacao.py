"""Aba 2: Search × Vector × RRF da aplicação e motivo de fallback da fusão."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from . import busca_lexical, conexao, indices, vizinhos

# ── Search vs Vector vs RRF (tab 2) ──────────────────────────────────────────
def _rrf_fuse(text_res: list, vec_res: list, k: int = 60, limit: int = 10) -> list:
    """Reciprocal Rank Fusion keyed by produto_id (names can collide in a
    template-generated catalog)."""
    def key(doc):
        return doc.get("produto_id") or doc.get("nome")

    rrf_map, seen_s, seen_v = {}, set(), set()
    for rank, doc in enumerate(text_res or []):
        kk = key(doc)
        if kk in seen_s:
            continue
        seen_s.add(kk)
        rrf_map.setdefault(kk, {"doc": doc, "rrf": 0, "s": None, "v": None})
        rrf_map[kk]["rrf"] += 1 / (k + rank + 1)
        rrf_map[kk]["s"] = rank + 1
    for rank, doc in enumerate(vec_res or []):
        kk = key(doc)
        if kk in seen_v:
            continue
        seen_v.add(kk)
        rrf_map.setdefault(kk, {"doc": doc, "rrf": 0, "s": None, "v": None})
        rrf_map[kk]["rrf"] += 1 / (k + rank + 1)
        rrf_map[kk]["v"] = rank + 1
    return sorted(rrf_map.values(), key=lambda x: x["rrf"], reverse=True)[:limit]


def compare_search_vector(query: str, mode: str = "phrase") -> dict:
    """Lexical vs semantic, side by side.
    mode="phrase"   → exact phrase on nome (the classic '0 results' moment)
    mode="compound" → the same e-commerce operator from tab 1 (fair comparison)
    When produtos_vector also has a lexical index, both engines run over the
    SAME corpus, so the RRF column compares like with like."""
    proj = {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "marca": 1, "categoria": 1,
                         "preco": 1, "avaliacao_media": 1, "score": {"$meta": "searchScore"}}}
    if mode == "compound":
        search_op = busca_lexical.build_search_op(query, with_synonyms=False, boost_business=False)
    else:
        search_op = {"phrase": {"query": query, "path": "nome"}}

    same_index = indices.vector_collection_search_index()
    search_coll = "produtos_vector" if same_index else "produtos"
    search_index = same_index or "produtos_search"

    search_pipeline = [
        {"$search": {"index": search_index, **search_op}},
        {"$limit": 10}, proj,
    ]
    embed_text = vizinhos.embed_query_text(query)  # leaves Atlas for Voyage: masked (ADR-004)
    vector_pipeline = [
        {"$vectorSearch": {"index": "produtos_vector", "path": "descricao",
                           "query": embed_text,
                           # 15x multiplier: unfiltered comparison, matches the
                           # ratio this tab shipped with.
                           "numCandidates": vizinhos._num_candidates(10, multiplier=15), "limit": 10}},
        {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "marca": 1, "categoria": 1, "preco": 1,
                      "avaliacao_media": 1, "score": {"$meta": "vectorSearchScore"}}},
    ]

    t0 = time.time()
    text_res, err_s = conexao.safe_aggregate(search_coll, search_pipeline)
    t_search = (time.time() - t0) * 1000
    t0 = time.time()
    if embed_text is None:  # mask failed: never send the raw text to Voyage
        vec_res, err_v, vector_pipeline = None, vizinhos.PII_MASK_UNAVAILABLE, None
    elif err_s == conexao.ATLAS_UNREACHABLE:  # same cluster: the vector leg would wait the timeout again
        vec_res, err_v = None, conexao.ATLAS_UNREACHABLE
    else:
        vec_res, err_v = conexao.safe_aggregate("produtos_vector", vector_pipeline)
    t_vector = (time.time() - t0) * 1000

    fused = _rrf_fuse(text_res, vec_res, k=60, limit=10)

    # Machine-readable degradation signal — err_s/err_v are nested under
    # search/vector already, but the UI needs a top-level flag to badge
    # "index missing/building" instead of rendering a silent "no results".
    degraded = {"search": err_s, "vector": err_v} if (err_s or err_v) else None

    return {
        "search":  {"results": text_res or [], "error": err_s,
                    "pipeline": search_pipeline, "elapsed_ms": round(t_search)},
        "vector":  {"results": vec_res or [],  "error": err_v,
                    "pipeline": vector_pipeline, "elapsed_ms": round(t_vector)},
        "hybrid":  [{"nome": x["doc"].get("nome"), "categoria": x["doc"].get("categoria"),
                     "preco": x["doc"].get("preco"), "rrf": round(x["rrf"], 5),
                     "rank_search": x["s"], "rank_vector": x["v"],
                     "both": bool(x["s"] and x["v"])} for x in fused],
        "mode": mode,
        # True → PII was masked out of the text sent to Voyage (ADR-004).
        "embed_query_masked": embed_text is not None and embed_text != query,
        # True → both engines queried the same 500K collection (honest fusion).
        "same_corpus": bool(same_index),
        "elapsed_ms": round(t_search + t_vector),
        "degraded": degraded,
    }


# ── Tunable Hybrid RRF (tab 3) ───────────────────────────────────────────────
def hybrid_rrf(query: str, k=60, n_search=20, n_vector=20) -> dict:
    # Same corpus for both engines whenever produtos_vector has a lexical index
    same_index = indices.vector_collection_search_index()
    search_coll = "produtos_vector" if same_index else "produtos"
    search_index = same_index or "produtos_search"

    s_pipe = [
        {"$search": {"index": search_index, "compound": {"should": [
            {"autocomplete": {"query": query, "path": "nome",
                              "fuzzy": {"maxEdits": 1}, "score": {"boost": {"value": 3}}}},
            {"text": {"query": query, "path": "descricao", "fuzzy": {"maxEdits": 1}}},
        ]}}},
        {"$limit": n_search},
        {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "categoria": 1, "preco": 1,
                      "search_score": {"$meta": "searchScore"}}},
    ]
    embed_text = vizinhos.embed_query_text(query)  # leaves Atlas for Voyage: masked (ADR-004)
    if embed_text is None:
        reason = f"busca vetorial: {vizinhos.PII_MASK_UNAVAILABLE}"
        return {"error": reason, "reason": reason, "fused": [], "counts": {}}
    v_pipe = [
        {"$vectorSearch": {"index": "produtos_vector", "path": "descricao",
                           "query": embed_text, "numCandidates": vizinhos._num_candidates(n_vector), "limit": n_vector}},
        {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "categoria": 1, "preco": 1,
                      "vector_score": {"$meta": "vectorSearchScore"}}},
    ]

    t0 = time.time()
    # As duas pernas são independentes — em paralelo o híbrido responde no
    # tempo da perna mais lenta, não na soma das duas.
    with ThreadPoolExecutor(max_workers=2) as pool:
        search_future = pool.submit(conexao.safe_aggregate, search_coll, s_pipe)
        vector_res, err_v = conexao.safe_aggregate("produtos_vector", v_pipe)
        search_res, err_s = search_future.result()
    elapsed = (time.time() - t0) * 1000

    if err_s or err_v:
        # Name which engine failed and why — a bare "err_s or err_v" hides
        # whether it was the lexical or the vector side (or both).
        parts = []
        if err_s:
            parts.append(f"busca textual: {err_s}")
        if err_v:
            parts.append(f"busca vetorial: {err_v}")
        reason = " · ".join(parts)
        return {"error": reason, "reason": reason, "fused": [], "counts": {}}

    fused = _rrf_fuse(search_res, vector_res, k=k, limit=20)

    only_s = sum(1 for x in fused if x["s"] and not x["v"])
    only_v = sum(1 for x in fused if x["v"] and not x["s"])
    both   = sum(1 for x in fused if x["s"] and x["v"])

    return {
        "fused": [{"nome": x["doc"].get("nome"), "categoria": x["doc"].get("categoria"),
                   "preco": x["doc"].get("preco"), "rrf": round(x["rrf"], 5),
                   "rank_search": x["s"], "rank_vector": x["v"],
                   "both": bool(x["s"] and x["v"]),
                   "s_score": round(1/(k + x["s"]), 5) if x["s"] else 0,
                   "v_score": round(1/(k + x["v"]), 5) if x["v"] else 0} for x in fused],
        "counts": {"only_search": only_s, "only_vector": only_v, "both": both,
                   "n_search": len(search_res), "n_vector": len(vector_res)},
        "same_corpus": bool(same_index),
        "embed_query_masked": embed_text != query,
        "elapsed_ms": round(elapsed),
        "k": k,
    }


def _fusion_fallback_reason(stage: str, err: str | None = None) -> str:
    """Why the native fusion stage did not run — names the real cause: a
    lexical index on produtos_vector that is still building, an index that is
    not queryable, or a stage the cluster rejected."""
    if err and err.startswith(indices.INDEX_UNAVAILABLE):
        return f"{err} Tentando o RRF na aplicação."
    if err:
        return f"{stage} indisponível neste cluster ({err[:120]}) — usando RRF na aplicação."
    pending = [ix for ix in indices.get_search_indexes("produtos_vector") if ix.get("type") != "vectorSearch"]
    if pending:
        ix = pending[0]
        return (f"{stage} aguarda o índice lexical {ix.get('name')} em produtos_vector "
                f"({ix.get('status', 'UNKNOWN')}, ainda não consultável). Exibindo RRF calculado na aplicação.")
    return (f"{stage} exige os dois índices na MESMA coleção — crie um "
            "índice Atlas Search em produtos_vector (veja scripts/populate_marketplace.py). "
            "Exibindo RRF calculado na aplicação.")
