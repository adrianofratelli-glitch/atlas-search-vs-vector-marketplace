"""Híbrido didático $scoreFusion com detecção de colapso do minMaxScaler."""

from __future__ import annotations

import time

from . import comparacao, conexao, indices, vizinhos

# ── Hybrid via NATIVE $scoreFusion (Relative Score Fusion) ──────────────────
def _parse_score_fusion_details(doc: dict) -> dict:
    """Extract per-pipeline normalized + raw scores from $scoreFusion scoreDetails —
    defensively, since the exact shape varies by server version."""
    out = {"s_score": None, "v_score": None, "s_raw": None, "v_raw": None}
    sd = doc.get("scoreDetails") or {}
    details = sd.get("details")
    if not details:
        conexao.logger.warning(
            "scoreFusion scoreDetails missing 'details' — unexpected shape for this "
            "Atlas version. scoreDetails keys=%s scoreDetails=%r",
            list(sd.keys()), sd,
        )
        return out
    for d in details:
        name = d.get("inputPipelineName", "")
        value = d.get("value")
        raw = d.get("inputPipelineRawScore")
        if not isinstance(value, (int, float)):  # absent pipelines report "NA"
            value = None
        if not isinstance(raw, (int, float)):
            raw = None
        if name == "textual":
            out["s_score"] = value
            out["s_raw"] = raw
        elif name == "semantico":
            out["v_score"] = value
            out["v_raw"] = raw
    return out


def hybrid_score_fusion(query: str, limit: int = 20) -> dict:
    """Hybrid search with the NATIVE $scoreFusion stage — Relative Score
    Fusion (RSF). Unlike $rankFusion (rank-only), this combines the actual
    relevance SCORE of each sub-pipeline: normalizes both to 0-1 (minMaxScaler)
    then averages the weighted values. Same same-collection requirement as
    $rankFusion. Anything missing → falls back to the application RRF."""
    search_index = indices.vector_collection_search_index()
    if not search_index:
        fb = comparacao.hybrid_rrf(query, k=60, n_search=limit, n_vector=limit)
        return {
            "native": False,
            "reason": comparacao._fusion_fallback_reason("$scoreFusion"), "error": fb.get("error"),
            "fused": fb.get("fused", []), "counts": fb.get("counts", {}),
            "embed_query_masked": bool(fb.get("embed_query_masked")),
            "elapsed_ms": fb.get("elapsed_ms", 0), "pipeline": None,
        }

    embed_text = vizinhos.embed_query_text(query)  # leaves Atlas for Voyage: masked (ADR-004)
    if embed_text is None:
        return {"native": False, "error": vizinhos.PII_MASK_UNAVAILABLE, "reason": vizinhos.PII_MASK_UNAVAILABLE,
                "fused": [], "counts": {}, "elapsed_ms": 0, "pipeline": None,
                "embed_query_masked": False}

    pipeline = [
        {"$scoreFusion": {
            "input": {
                "pipelines": {
                    "textual": [
                        {"$search": {"index": search_index, "compound": {"should": [
                            {"autocomplete": {"query": query, "path": "nome", "fuzzy": {"maxEdits": 1}}},
                            {"text": {"query": query, "path": "descricao", "fuzzy": {"maxEdits": 1}}},
                        ]}}},
                        {"$limit": limit},
                    ],
                    "semantico": [
                        {"$vectorSearch": {"index": "produtos_vector", "path": "descricao",
                                           "query": embed_text, "numCandidates": vizinhos._num_candidates(limit), "limit": limit}},
                    ],
                },
                "normalization": "minMaxScaler",
            },
            "combination": {"weights": {"textual": 1, "semantico": 1}, "method": "avg"},
            "scoreDetails": True,
        }},
        {"$limit": limit},
        {"$project": {"_id": 0, "produto_id": 1, "nome": 1, "categoria": 1, "preco": 1,
                      "score": {"$meta": "score"},
                      "scoreDetails": {"$meta": "scoreDetails"}}},
    ]
    t0 = time.time()
    results, err = conexao.safe_aggregate("produtos_vector", pipeline)
    elapsed = (time.time() - t0) * 1000

    if err:
        # e.g. cluster below the $scoreFusion minimum version
        fb = comparacao.hybrid_rrf(query, k=60, n_search=limit, n_vector=limit)
        return {
            "native": False,
            "reason": comparacao._fusion_fallback_reason("$scoreFusion", err), "error": fb.get("error"),
            "fused": fb.get("fused", []), "counts": fb.get("counts", {}),
            "embed_query_masked": bool(fb.get("embed_query_masked")),
            "elapsed_ms": fb.get("elapsed_ms", 0), "pipeline": pipeline,
        }

    fused = []
    for doc in results or []:
        scores = _parse_score_fusion_details(doc)
        fused.append({
            "nome": doc.get("nome"), "categoria": doc.get("categoria"),
            "preco": doc.get("preco"), "score": round(doc.get("score", 0), 5),
            "s_score": round(scores["s_score"], 5) if scores["s_score"] is not None else 0,
            "v_score": round(scores["v_score"], 5) if scores["v_score"] is not None else 0,
            "both": bool(scores["s_score"] is not None and scores["v_score"] is not None),
        })
    only_s = sum(1 for x in fused if x["s_score"] and not x["v_score"])
    only_v = sum(1 for x in fused if x["v_score"] and not x["s_score"])
    both   = sum(1 for x in fused if x["both"])

    # Observed bug in this cluster's $scoreFusion: minMaxScaler normalization can
    # collapse EVERY document's combined score to 0 — even documents with a
    # genuinely non-zero raw score in one sub-pipeline (verified by inspecting
    # scoreDetails directly: inputPipelineRawScore > 0 but value == 0 regardless).
    # Detect the visible symptom (every combined score is 0) rather than silently
    # showing a meaningless, non-discriminating ranking.
    degraded_reason = None
    if fused and all(x["score"] == 0 for x in fused):
        degraded_reason = (
            "$scoreFusion executou no servidor, mas a normalização minMaxScaler "
            "colapsou o score combinado de TODOS os resultados para 0 (bug observado "
            "neste cluster — confirmado inspecionando scoreDetails diretamente: "
            "inputPipelineRawScore > 0 em alguns documentos, mas value sempre 0). "
            "O ranking exibido não é discriminativo. Limitação atual do Atlas, não "
            "da aplicação — considere $rankFusion (RRF) até isso ser corrigido."
        )

    return {
        "native": True,
        "degraded_reason": degraded_reason,
        "fused": fused,
        "counts": {"only_search": only_s, "only_vector": only_v, "both": both,
                   "n_search": limit, "n_vector": limit},
        "elapsed_ms": round(elapsed), "pipeline": pipeline,
        "embed_query_masked": embed_text != query,
    }
