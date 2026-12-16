"""Carga do .env, cliente MongoDB com timeouts explícitos, `db` e `safe_aggregate` (retry e erro legível)."""

from __future__ import annotations

import logging
import os
import time

from pymongo import MongoClient
from pymongo.errors import AutoReconnect, ConnectionFailure, ExecutionTimeout, NetworkTimeout, PyMongoError, ServerSelectionTimeoutError, WaitQueueTimeoutError
from dotenv import load_dotenv

logger = logging.getLogger("searchxvector.atlas")

# Load the .env at the project root (self-contained — does not depend on main.py).
# This file is backend/atlas/conexao.py, so the root is two levels up.
load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"), override=False)

logger = logging.getLogger("searchxvector.atlas")

MONGODB_URI = os.getenv("MONGODB_URI")
DB_NAME     = os.getenv("DB_NAME", "POC")
QUERY_TIMEOUT_MS = 10_000

# Explicit timeouts (never the driver's 30 s defaults): a dead cluster turns
# into a readable error in ~5 s instead of a hung request.
_client = MongoClient(
    MONGODB_URI,
    appname="search-e-vector-marketplace",
    serverSelectionTimeoutMS=int(os.getenv("MONGODB_SERVER_SELECTION_TIMEOUT_MS", "5000")),
    connectTimeoutMS=5000,
    socketTimeoutMS=15000,
    waitQueueTimeoutMS=5000,
    retryReads=True,
    maxPoolSize=max(1, int(os.getenv("MONGODB_MAX_POOL_SIZE", "50"))),
)

QUERY_TIMEOUT_MSG = "Operação cancelada — tempo limite de 10s atingido."
ATLAS_UNREACHABLE = ("Atlas inacessível no momento (rede, IP fora da access list ou cluster pausado). "
                     "Verifique /health e tente novamente em instantes.")
# One extra attempt for transient failures (connection reset, primary
# election, autoEmbed/Voyage throttling). Set MONGODB_APP_RETRIES=0 to disable.
APP_RETRIES = max(0, int(os.getenv("MONGODB_APP_RETRIES", "1")))
_TRANSIENT = (AutoReconnect, NetworkTimeout)
_PROVIDER_TRANSIENT_HINTS = ("429", "rate limit", "too many requests", "503", "502",
                             "service unavailable", "temporarily unavailable")
db = _client[DB_NAME]  # lazy connection — only connects on the first query


# ── Safe execution helper ────────────────────────────────────────────────────
def safe_aggregate(collection: str, pipeline: list):
    """Run an aggregate with friendly error handling. Returns (results, error).

    NOTE (known ambiguity): a 10s ExecutionTimeout does not tell us whether the
    bottleneck was the MongoDB cluster itself or the external embedding
    provider (Voyage AI, via autoEmbed on $vectorSearch/$search). The driver
    does not currently surface that distinction in the exception; explain()
    would be needed to separate "cluster-side" from "provider-side" latency,
    and we don't run explain() on the hot path. Flagging this for whoever
    debugs a timeout spike later — check Atlas metrics for autoEmbed latency
    before assuming a cluster-side regression.
    """
    # A missing or not-yet-queryable search index does NOT raise: $search,
    # $searchMeta and $vectorSearch just return nothing (measured on Atlas
    # 9.0.7), and inside $rankFusion the other leg silently fills the page.
    # Check $listSearchIndexes first, and re-check on an empty answer (at most
    # once per _INDEX_RECHECK_TTL: zero lexical hits is a normal demo answer).
    unavailable = indices.check_search_indexes(collection, pipeline)
    if unavailable:
        return None, unavailable
    for attempt in range(APP_RETRIES + 1):
        try:
            results = list(db[collection].aggregate(pipeline, maxTimeMS=QUERY_TIMEOUT_MS))
            if not results:
                unavailable = indices.check_search_indexes(collection, pipeline, max_age=indices._INDEX_RECHECK_TTL)
                if unavailable:
                    return None, unavailable
            return results, None
        except ExecutionTimeout:
            return None, QUERY_TIMEOUT_MSG
        except (ServerSelectionTimeoutError, WaitQueueTimeoutError):
            logger.warning("atlas unreachable collection=%s", collection)
            return None, ATLAS_UNREACHABLE
        except _TRANSIENT:
            if attempt < APP_RETRIES:
                time.sleep(0.2 * (attempt + 1))
                continue
            logger.warning("atlas transient failure persisted collection=%s", collection, exc_info=True)
            return None, ATLAS_UNREACHABLE
        except ConnectionFailure:
            logger.warning("atlas connection failure collection=%s", collection, exc_info=True)
            return None, ATLAS_UNREACHABLE
        except PyMongoError as e:
            msg = str(e)
            low = msg.lower()
            if "index not found" in low or "no such index" in low:
                # The lexical/vector index on this collection may be mid-rebuild or
                # dropped — the 60s TTL cache in get_search_indexes() could still be
                # holding a stale "index exists" view. Force the next read to hit
                # $listSearchIndexes for real, so "same corpus" badges and native
                # $rankFusion eligibility reflect the current state, not a cached one.
                indices.invalidate_index_cache(collection)
                return None, "Índice não encontrado. Verifique se o Search/Vector index está READY no Atlas."
            if "synonym" in low:
                return None, "synonym-analyzer"  # flag for graceful fallback
            if ("embed" in low or "voyage" in low) and any(h in low for h in _PROVIDER_TRANSIENT_HINTS):
                # autoEmbed calls Voyage server-side; its throttling surfaces here.
                if attempt < APP_RETRIES:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                logger.warning("autoEmbed provider throttled collection=%s", collection)
                return None, ("Provedor de embeddings (Voyage via autoEmbed) indisponível ou limitado. "
                              "A busca textual segue funcionando; tente a vetorial em instantes.")
            logger.warning("aggregate rejected collection=%s", collection, exc_info=True)
            return None, "Consulta MongoDB rejeitada. Consulte o request-id nos logs do backend."
        except Exception:
            logger.exception("aggregate failed collection=%s", collection)
            return None, "Falha interna ao executar a consulta MongoDB."
    return None, "Falha interna ao executar a consulta MongoDB."


# Módulos posteriores na ordem do pacote: importados no fim (uso só em tempo de chamada).
from . import indices  # noqa: E402
