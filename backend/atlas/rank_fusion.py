"""Híbrido nativo $rankFusion: desempate lexical (ADR-002), $rerank opcional (ADR-003)."""

from __future__ import annotations

import os
import time

from . import comparacao, conexao, indices, vizinhos

# ── Hybrid via NATIVE $rankFusion — with graceful fallback ───────────────────
def _parse_rank_fusion_details(doc: dict) -> dict:
    """Extract per-pipeline ranks from $rankFusion scoreDetails (defensively —
    the exact shape varies by server version)."""
    out = {"rank_search": None, "rank_vector": None}
    sd = doc.get("scoreDetails") or {}
    details = sd.get("details")
    if not details:
        # Unexpected shape for this Atlas version — silently leaving rank_search/
        # rank_vector as None would make "both" report False even when the doc
        # DID appear in both sub-pipelines. Log the shape we actually got so a
        # future debugging session can see what changed across Atlas versions.
        conexao.logger.warning(
            "rankFusion scoreDetails missing 'details' — unexpected shape for this "
            "Atlas version. scoreDetails keys=%s scoreDetails=%r",
            list(sd.keys()), sd,
        )
        return out
    for d in details:
        name = d.get("inputPipelineName", "")
        rank = d.get("rank")
        if not isinstance(rank, int):  # absent pipelines report rank "NA"
            rank = None
        if name == "textual":
            out["rank_search"] = rank
        elif name == "semantico":
            out["rank_vector"] = rank
    return out


# $rankFusion ranks each input pipeline by its score with shared ranks for
# ties (competition ranking: 1, 1, 1, ..., 103). The catalog has dozens of
# units per model (one per color) with the SAME BM25 score, so without a
# tie-breaker the whole lexical top N came out with rank_search=1 — each worth
# 1/61, the same as the vector rank 1 — and the final $limit crowded the vector
# results out (ADR-002). Sorting the $search by score and then by a unique,
# sortable field (produto_id is indexed as token) gives positional ranks 1..N,
# the same RRF the application computes. Order of relevance is unchanged.
RANK_FUSION_LEXICAL_SORT = {"score": {"$meta": "searchScore", "order": -1}, "produto_id": 1}
RANK_FUSION_TIES_REASON = (
    "O índice lexical de produtos_vector não declara produto_id como token, então o "
    "$search não pode desempatar o score. Documentos com o mesmo score saem todos com "
    "rank_search=1 e podem empurrar os resultados vetoriais para fora do topo. Recrie "
    "produtos_vector_search com produto_id: token (scripts/populate_marketplace.py).")


def rank_fusion_tiebreak_supported(search_index: str) -> bool:
    """True when the lexical index on produtos_vector can sort by produto_id
    (token mapping) — the precondition for RANK_FUSION_LEXICAL_SORT."""
    for ix in indices.get_search_indexes("produtos_vector"):
        if ix.get("name") == search_index:
            return "token" in indices._field_types(ix, "produto_id")
    return False


# Optional cascade: $rankFusion -> $rerank (Voyage reranker run by Atlas).
# Measured on the 26-query golden set (ADR-003): recall@5 0.92 -> 0.96,
# MRR 0.85 -> 0.96, p50 664 -> 913 ms. Opt-in: one Voyage rerank call per query.
RERANK_MODEL = os.getenv("RERANK_MODEL", "rerank-2.5")


def rerank_query_text(query: str) -> str | None:
    """Text sent to the Voyage reranker: same mask as the embedding leg
    (embed_query_text). None when the mask failed: the caller skips $rerank."""
    return vizinhos.embed_query_text(query)


def rerank_stages(query: str, num_docs: int) -> list:
    """$rerank after the fusion (pure; `query` must already be masked, see
    rerank_query_text). $rerank replaces $meta "score", so the RRF score and
    its scoreDetails are kept in fields first."""
    return [
        {"$addFields": {"rrf_score": {"$meta": "score"}, "rrf_details": {"$meta": "scoreDetails"}}},
        {"$rerank": {"query": {"text": query}, "path": "descricao",
                     "numDocsToRerank": max(1, min(num_docs, 1000)), "model": RERANK_MODEL}},
    ]


def hybrid_native(query: str, limit: int = 20, rerank: bool = False) -> dict:
    """Hybrid search with the NATIVE $rankFusion stage — the fusion happens
    server-side, in one aggregation, with no application code. Requirements:
      • MongoDB 8.1+ ($rankFusion stage)
      • BOTH indexes on the SAME collection (sub-pipelines share the target
        collection) — i.e. a lexical search index on produtos_vector.
    Anything missing → falls back to the application RRF and says why.
    rerank=True appends $rerank over the fused candidates (up to 2*limit);
    if the cluster rejects it, the plain $rankFusion answer comes back with
    rerank.applied=False and the reason."""
    search_index = indices.vector_collection_search_index()
    if not search_index:
        fb = comparacao.hybrid_rrf(query, k=60, n_search=limit, n_vector=limit)
        return {
            "native": False,
            "reason": comparacao._fusion_fallback_reason("$rankFusion"), "error": fb.get("error"),
            "fused": fb.get("fused", []), "counts": fb.get("counts", {}),
            "embed_query_masked": bool(fb.get("embed_query_masked")),
            "elapsed_ms": fb.get("elapsed_ms", 0), "k": 60, "pipeline": None,
            "rerank": {"requested": rerank, "applied": False, "model": None,
                       "reason": "sem $rankFusion nativo, o $rerank não roda" if rerank else None},
        }

    embed_text = vizinhos.embed_query_text(query)  # leaves Atlas for Voyage: masked (ADR-004)
    if embed_text is None:
        # Fail-closed: no raw text to Voyage, and a hybrid without its vector
        # leg would not be the hybrid the tab claims to show.
        return {
            "native": False, "error": vizinhos.PII_MASK_UNAVAILABLE, "reason": vizinhos.PII_MASK_UNAVAILABLE,
            "fused": [], "counts": {}, "elapsed_ms": 0, "k": 60, "pipeline": None,
            "embed_query_masked": False,
            "rerank": {"requested": rerank, "applied": False, "model": RERANK_MODEL if rerank else None,
                       "reason": vizinhos.PII_MASK_UNAVAILABLE if rerank else None},
        }

    tiebreak = rank_fusion_tiebreak_supported(search_index)
    lexical_sort = {"sort": RANK_FUSION_LEXICAL_SORT} if tiebreak else {}
    pipeline = [
        {"$rankFusion": {
            "input": {"pipelines": {
                "textual": [
                    {"$search": {"index": search_index, "compound": {"should": [
                        {"autocomplete": {"query": query, "path": "nome", "fuzzy": {"maxEdits": 1}}},
                        {"text": {"query": query, "path": "descricao", "fuzzy": {"maxEdits": 1}}},
                    ]}, **lexical_sort}},
                    {"$limit": limit},
                ],
                "semantico": [
                    {"$vectorSearch": {"index": "produtos_vector", "path": "descricao",
                                       "query": embed_text, "numCandidates": vizinhos._num_candidates(limit), "limit": limit}},
                ],
            }},
            "combination": {"weights": {"textual": 1, "semantico": 1}},
            "scoreDetails": True,
        }},
    ]
    if rerank:
        # Same masked text as the vector leg (mask failure already returned above).
        pipeline += rerank_stages(embed_text, 2 * limit)
        project = {"rrf_score": 1, "rerank_score": {"$meta": "score"}, "scoreDetails": "$rrf_details"}
    else:
        project = {"score": {"$meta": "score"}, "scoreDetails": {"$meta": "scoreDetails"}}
    pipeline += [
        {"$limit": limit},
        {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "categoria": 1, "preco": 1, **project}},
    ]
    t0 = time.time()
    results, err = conexao.safe_aggregate("produtos_vector", pipeline)
    elapsed = (time.time() - t0) * 1000

    if err and rerank and err in (conexao.ATLAS_UNREACHABLE, conexao.QUERY_TIMEOUT_MSG):
        # Cluster down or the whole aggregation timed out: not the reranker's
        # fault, and a fallback would only wait again. Report it as is.
        return {
            "native": False, "error": err, "reason": err, "fused": [], "counts": {},
            "elapsed_ms": round(elapsed), "k": 60, "pipeline": pipeline,
            "rerank": {"requested": True, "applied": False, "model": RERANK_MODEL, "reason": None},
        }

    if err and rerank and not err.startswith(indices.INDEX_UNAVAILABLE):
        # $rerank rejected (server without the stage, reranker throttled):
        # answer with the plain fusion and say so.
        plain = hybrid_native(query, limit=limit, rerank=False)
        plain["rerank"] = {"requested": True, "applied": False, "model": RERANK_MODEL,
                           "reason": f"$rerank indisponível ({err[:120]}); exibindo só o $rankFusion."}
        return plain

    if err:
        # e.g. MongoDB 8.0 → no $rankFusion stage
        fb = comparacao.hybrid_rrf(query, k=60, n_search=limit, n_vector=limit)
        return {
            "native": False,
            "reason": comparacao._fusion_fallback_reason("$rankFusion", err), "error": fb.get("error"),
            "fused": fb.get("fused", []), "counts": fb.get("counts", {}),
            "embed_query_masked": bool(fb.get("embed_query_masked")),
            "elapsed_ms": fb.get("elapsed_ms", 0), "k": 60, "pipeline": pipeline,
            "rerank": {"requested": rerank, "applied": False, "model": None,
                       "reason": "sem $rankFusion nativo, o $rerank não roda" if rerank else None},
        }

    fused = []
    for doc in results or []:
        ranks = _parse_rank_fusion_details(doc)
        rrf = doc.get("rrf_score") if rerank else doc.get("score")
        fused.append({
            "nome": doc.get("nome"), "categoria": doc.get("categoria"),
            "preco": doc.get("preco"), "rrf": round(rrf or 0, 5),
            **({"rerank_score": round(doc.get("rerank_score") or 0, 5)} if rerank else {}),
            "rank_search": ranks["rank_search"], "rank_vector": ranks["rank_vector"],
            "both": bool(ranks["rank_search"] and ranks["rank_vector"]),
            "s_score": round(1 / (60 + ranks["rank_search"]), 5) if ranks["rank_search"] else 0,
            "v_score": round(1 / (60 + ranks["rank_vector"]), 5) if ranks["rank_vector"] else 0,
        })
    only_s = sum(1 for x in fused if x["rank_search"] and not x["rank_vector"])
    only_v = sum(1 for x in fused if x["rank_vector"] and not x["rank_search"])
    both   = sum(1 for x in fused if x["rank_search"] and x["rank_vector"])

    return {
        "native": True,
        # Still native, but without the tie-breaker the lexical ranks can tie.
        "degraded_reason": None if tiebreak else RANK_FUSION_TIES_REASON,
        "fused": fused,
        "counts": {"only_search": only_s, "only_vector": only_v, "both": both,
                   "n_search": limit, "n_vector": limit},
        "elapsed_ms": round(elapsed), "k": 60, "pipeline": pipeline,
        "embed_query_masked": embed_text != query,
        "rerank": {"requested": rerank, "applied": rerank, "model": RERANK_MODEL if rerank else None,
                   "reason": None},
    }
