"""
atlas.py — MongoDB Atlas data-access layer.
Atlas Search, Vector Search, Hybrid RRF, and facet pipelines,
exposed as pure functions for the FastAPI layer.
"""

from __future__ import annotations

import sys
import types

# Ordem de import = ordem de registro das rotas (e do OpenAPI).
from . import conexao, indices, analitica, vizinhos, avaliacoes, busca_lexical, comparacao, rank_fusion, score_fusion  # noqa: F401

# Nome de topo -> submódulo dono. Leitura de `api.X` resolve no dono (sempre o valor atual);
# troca (monkeypatch) tem de ser feita no dono, senão não vale para quem chama.
_DONO = {
    **dict.fromkeys(('APP_RETRIES', 'ATLAS_UNREACHABLE', 'DB_NAME', 'MONGODB_URI', 'QUERY_TIMEOUT_MS', 'QUERY_TIMEOUT_MSG', '_PROVIDER_TRANSIENT_HINTS', '_TRANSIENT', '_client', 'db', 'logger', 'safe_aggregate'), 'conexao'),
    **dict.fromkeys(('INDEX_UNAVAILABLE', '_INDEX_CACHE_TTL', '_INDEX_RECHECK_TTL', '_SEARCH_STAGES', '_field_types', '_index_cache', '_index_listing', 'check_search_indexes', 'get_index_status', 'get_search_indexes', 'get_stats', 'index_unavailable_reason', 'invalidate_index_cache', 'search_filter_caps', 'search_indexes_used', 'vector_collection_search_index'), 'indices'),
    **dict.fromkeys(('get_analytics',), 'analitica'),
    **dict.fromkeys(('PII_MASK_UNAVAILABLE', '_num_candidates', 'embed_query_text', 'find_similar'), 'vizinhos'),
    **dict.fromkeys(('_FALLBACK_TTL', '_REVIEWED_TTL', '_fallback_cache', '_get_reviewed', '_reviewed_cache', 'get_product_and_reviews'), 'avaliacoes'),
    **dict.fromkeys(('_apply_search_filters', '_business_score', 'atlas_search', 'build_filters', 'build_search_op', 'build_search_pipeline', 'search_facets'), 'busca_lexical'),
    **dict.fromkeys(('_fusion_fallback_reason', '_rrf_fuse', 'compare_search_vector', 'hybrid_rrf'), 'comparacao'),
    **dict.fromkeys(('RANK_FUSION_LEXICAL_SORT', 'RANK_FUSION_TIES_REASON', 'RERANK_MODEL', '_parse_rank_fusion_details', 'hybrid_native', 'rank_fusion_tiebreak_supported', 'rerank_query_text', 'rerank_stages'), 'rank_fusion'),
    **dict.fromkeys(('_parse_score_fusion_details', 'hybrid_score_fusion'), 'score_fusion'),
}

# Nome importado -> submódulos que o usam. Leitura no pacote devolve o do primeiro; troca no pacote
# não alcançaria nenhum deles, então é recusada: troque em cada submódulo (ou no módulo de origem).
_IMPORTADOS = {
    'AutoReconnect': ('conexao',),
    'ConnectionFailure': ('conexao',),
    'ExecutionTimeout': ('conexao',),
    'MongoClient': ('conexao',),
    'NetworkTimeout': ('conexao',),
    'PyMongoError': ('conexao',),
    'ServerSelectionTimeoutError': ('conexao',),
    'ThreadPoolExecutor': ('comparacao',),
    'WaitQueueTimeoutError': ('conexao',),
    'load_dotenv': ('conexao',),
    'logging': ('conexao',),
    'os': ('conexao', 'rank_fusion'),
    'time': ('analitica', 'avaliacoes', 'busca_lexical', 'comparacao', 'conexao', 'indices', 'rank_fusion', 'score_fusion'),
}

class _Pacote(types.ModuleType):
    def __getattr__(self, nome):
        modulo = _DONO.get(nome) or (_IMPORTADOS.get(nome) or (None,))[0]
        if modulo is None:
            raise AttributeError(f"module {__name__!r} has no attribute {nome!r}")
        # the package's own submodule, not sys.modules: a re-import elsewhere must not cross the wires
        return getattr(self.__dict__[modulo], nome)

    def __setattr__(self, nome, valor):
        if nome in _DONO:
            raise AttributeError(
                f"{nome!r} mora em {__name__}.{_DONO[nome]}: troque lá, senão quem chama não vê a troca"
            )
        if nome in _IMPORTADOS:
            raise AttributeError(
                f"{nome!r} é importado por {', '.join(f'{__name__}.{m}' for m in _IMPORTADOS[nome])}: troque em cada um"
            )
        super().__setattr__(nome, valor)


sys.modules[__name__].__class__ = _Pacote
