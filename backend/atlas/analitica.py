"""Analytics com Aggregation Framework ($facet)."""

from __future__ import annotations

import time

from . import conexao

# ── Analytics — Aggregation Framework ($facet) ───────────────────────────────
def get_analytics(full: bool = False) -> dict:
    """A single $facet runs several aggregations in parallel on the server.
    full=False → $sample of 12k docs (instant, demo default)
    full=True  → whole collection, to show the same pipeline over 20M docs"""
    pipeline = [
        {"$facet": {
            "por_categoria": [
                {"$group": {"_id": "$categoria", "total": {"$sum": 1},
                            "preco_medio": {"$avg": "$preco"},
                            "avaliacao_media": {"$avg": "$avaliacao_media"}}},
                {"$sort": {"total": -1}},
            ],
            "top_marcas": [
                {"$group": {"_id": "$marca", "total": {"$sum": 1}}},
                {"$sort": {"total": -1}}, {"$limit": 8},
            ],
            "faixa_preco": [
                {"$bucket": {
                    "groupBy": "$preco",
                    "boundaries": [0, 100, 500, 1000, 3000, 5000, 10000, 999999],
                    "default": "outros",
                    "output": {"total": {"$sum": 1}},
                }},
            ],
            "por_mes": [
                {"$match": {"created_at": {"$type": "date"}}},
                {"$group": {"_id": {"$dateToString": {"format": "%Y-%m", "date": "$created_at"}},
                            "total": {"$sum": 1}}},
                {"$sort": {"_id": 1}}, {"$limit": 12},
            ],
            "geral": [
                {"$group": {"_id": None,
                            "total": {"$sum": 1},
                            "preco_medio": {"$avg": "$preco"},
                            "desconto_medio": {"$avg": "$desconto_pct"},
                            "em_estoque": {"$sum": {"$cond": ["$em_estoque", 1, 0]}}}},
            ],
        }},
    ]
    if full:
        run_pipeline, timeout = pipeline, 60000
    else:
        # Representative sample keeps the tab instant on 20M docs
        run_pipeline, timeout = [{"$sample": {"size": 12000}}] + pipeline, 25000
    t0 = time.time()
    try:
        res = list(conexao.db["produtos"].aggregate(run_pipeline, maxTimeMS=timeout, allowDiskUse=True))
    except Exception:
        conexao.logger.exception("analytics aggregate failed full=%s", full)
        return {"error": "Falha ao executar a agregação analítica."}
    elapsed = (time.time() - t0) * 1000
    data = res[0] if res else {}
    geral = (data.get("geral") or [{}])[0]
    # $bucket omits EMPTY buckets, so labels must be keyed by the _id (lower
    # boundary) — mapping by array position shifts every label after a gap.
    faixa_labels = {0: "R$ 0–100", 100: "R$ 100–500", 500: "R$ 500–1K", 1000: "R$ 1K–3K",
                    3000: "R$ 3K–5K", 5000: "R$ 5K–10K", 10000: "R$ 10K+"}
    faixa = data.get("faixa_preco", [])
    return {
        "por_categoria": data.get("por_categoria", []),
        "top_marcas": data.get("top_marcas", []),
        "faixa_preco": [{"label": faixa_labels.get(b.get("_id"), str(b.get("_id"))),
                         "total": b.get("total", 0)} for b in faixa],
        "por_mes": data.get("por_mes", []),
        "geral": {
            # `or 0` — $avg over a field absent from the docs returns None
            "preco_medio": round(geral.get("preco_medio") or 0, 2),
            "desconto_medio": round(geral.get("desconto_medio") or 0, 1),
            "em_estoque_pct": round(100 * (geral.get("em_estoque") or 0) / max(geral.get("total") or 1, 1), 1),
            "amostra": geral.get("total", 0),
        },
        "full": full,
        "elapsed_ms": round(elapsed),
        "pipeline": run_pipeline,
    }
