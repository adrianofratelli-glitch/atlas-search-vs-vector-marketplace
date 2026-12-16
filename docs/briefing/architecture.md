# Arquitetura — atlas-search-vs-vector-marketplace

> Visão rápida pra responder "como isso é feito" sem precisar abrir o código. Queries e índices detalhados estão em `queries.md`. Telas e fluxos em `ui-flows.md`. Comportamento do agente de IA em `agent-behavior.md`.

## O que é

PoC de MongoDB Atlas Search & Vector Search sobre um catálogo sintético de marketplace (estilo Mercado Livre/Shopee). Cobre busca full-text, busca semântica, ranqueamento híbrido (`$rankFusion`/`$scoreFusion` nativos + RRF calculado na aplicação), analytics agregado, RAG sobre avaliações reais e um agente ReAct (LangGraph) com quatro ferramentas MongoDB.

Tese central: um cluster Atlas único cobre busca lexical, busca vetorial e busca híbrida — sem motor de busca externo nem vector DB separado. O catálogo fica em duas coleções do mesmo banco (`produtos` e `produtos_vector`), mantidas em sincronia por um change stream no próprio backend; não há fila, ETL nem job de embedding.

## Stack

- **Backend**: Python, FastAPI (`backend/main.py`), PyMongo direto (sem ODM), LangChain/LangGraph para o agente.
- **Frontend**: React 18 + Vite + LeafyGreen (design system MongoDB). React 18 é fixo — LeafyGreen não suporta React 19 ainda. `vite-plugin-node-polyfills` é obrigatório (dependência do LeafyGreen precisa de `Buffer`) — removê-lo não quebra o build, só deixa a página em branco.
- **Banco**: MongoDB Atlas — Atlas Search (lexical), Vector Search (autoEmbed com modelo `voyage-4`), Aggregation Framework.
- **LLM**: Claude (`claude-sonnet-5-5`) só pelo gateway Grove: `backend/llm_gateway.py` mantém a interface `ChatAnthropic` do LangChain e delega a chamada a `grove_client.create_message` (pacote `pov-shared`), com retry, circuit breaker e fallback ligados por padrão. Sem fallback para `ANTHROPIC_API_KEY`.
- **Tracing**: Langfuse v2 opcional e fail-open (`backend/langfuse_tracing.py`), trace criada depois da máscara de PII.
- **Observabilidade**: logging estruturado + `/api/metrics` e `/metrics` (Prometheus) em `backend/observability.py`.

## Componentes

```
frontend/src/tabs/*.jsx ──axios (src/api.js)──► backend/main.py (rotas FastAPI, modelos Pydantic)
                                                   ├── atlas/            TODOS os pipelines MongoDB (pacote; camada de acesso a dados)
                                                   ├── agent.py          agente ReAct LangGraph + 4 tools
                                                   ├── reviews.py        RAG de sumarização de avaliações
                                                   ├── catalog_sync.py   change stream produtos → produtos_vector
                                                   └── observability.py  logging estruturado + /api/metrics
```

Scripts de setup fora do backend:
- `scripts/populate_marketplace.py` — gera o catálogo sintético e popula as três coleções.
- `scripts/setup_search_indexes.py` — cria/corrige os índices Atlas Search e Vector Search (idempotente).

Onde encontrar cada coisa rapidamente:
- **Toda query e pipeline MongoDB**: `backend/atlas/` (é a regra do projeto — nada de aggregation espalhada por outros arquivos).
- **Rotas HTTP e validação de request**: `backend/main.py`.
- **Lógica do agente de IA e suas tools**: `backend/agent.py`.
- **RAG de reviews**: `backend/reviews.py`.
- **Definição de índices**: `scripts/setup_search_indexes.py`.
- **Geração/seed de dados**: `scripts/populate_marketplace.py`.

## Modelo de dados — banco `POC` (padrão; configurável via `DB_NAME`)

| Coleção | Volume | Papel |
|---|---|---|
| `produtos` | 500 mil no banco da demo (o gerador vai até 20 milhões, `TOTAL_DOCS`) | catálogo principal — Atlas Search lexical |
| `produtos_vector` | 500 mil (subset via `$sample`) | Vector Search (autoEmbed voyage-4) **+** índice lexical auxiliar |
| `avaliacoes` | 100 mil no banco da demo | reviews usadas no RAG e pelo agente |
| `sinonimos` | 7 | fonte do mapeamento `sinonimos_produtos` |
| `catalog_sync_state` | 1 | resume token e pausa do espelho `produtos → produtos_vector` |
| `marketplace_checkpoints` / `marketplace_checkpoint_writes` | — | memória do LangGraph (`MongoDBSaver`), chaveada por `thread_id`, TTL 30 dias |

### Por que duas coleções de produto

`produtos_vector` existe porque vetorizar o catálogo inteiro não agrega ao PoC quando ele está em escala de milhões e custa caro (embedding é cobrado). Na escala do gerador (20M), a busca lexical roda contra o catálogo inteiro e a vetorial/híbrida contra o subset de 500K; no banco atual da demo as duas coleções têm 500K. O banco `POC` é compartilhado com outras PoVs: este app só lê/escreve as coleções listadas acima.

### Como as duas coleções ficam em sincronia

O seed copia uma amostra (`$sample`, mantendo o `_id` de origem). Depois disso, `backend/catalog_sync.py` roda dentro do processo da API (thread daemon iniciada no startup do FastAPI) e assiste `produtos` com um change stream (`fullDocument: updateLookup`, pré-imagens habilitadas por `collMod`):

- insert / replace / update → `replace_one` em `produtos_vector` por `produto_id` (ou insert com o `_id` de origem); o autoEmbed gera o embedding da nova `descricao` dentro do Atlas;
- delete → remove a cópia por `_id` ou, via pré-imagem, por `produto_id`.

O resume token vai para `catalog_sync_state` (no máximo a cada 1 s), então um restart continua de onde parou dentro da janela do oplog; reaplicar é idempotente. `scripts/reset_demo.py --rebuild-catalog` pausa o espelho e grava um `skip_before` (cluster time) ao terminar, para o seed não ser copiado. `GET /health` mostra o estado (`catalog_sync`); `CATALOG_SYNC=0` só existe para desligar. Medido em 2026-10-09 (banco de teste, `scripts/bench_thesis.py --freshness --app-mirror`): cópia em 0,9 s, `$vectorSearch` encontra em 18,2 s, delete propagado em 0,5 s. Limite: o espelho só roda com a API no ar; escrita feita com a API parada é aplicada no próximo start se ainda estiver no oplog.

`produtos_vector` também carrega um **índice lexical próprio** (`produtos_vector_search`), além do vetorial. Motivo: `$rankFusion` e `$scoreFusion` nativos do MongoDB exigem que os dois sub-pipelines (textual e semântico) rodem na **mesma coleção**. Sem esse índice lexical extra, o híbrido nativo não é possível — só sobra o RRF calculado na aplicação.

## Fluxo de dados (exemplo: busca lexical)

1. Usuário digita uma query na aba "Busca full-text" (`frontend/src/tabs/AtlasSearch.jsx`).
2. `src/api.js` faz `POST /search` com query, filtros de categoria/preço/estoque.
3. `main.py` valida via Pydantic (`SearchReq`) e chama `atlas.atlas_search(...)`.
4. `backend/atlas/busca_lexical.py` monta o pipeline `$search` (ver `queries.md`), decide se os filtros rodam dentro do `$search` (`compound.filter`) ou viram `$match` posterior — depende dos tipos declarados no índice vivo, lidos via `$listSearchIndexes`.
5. Resultado + pipeline executado + flags de degradação voltam juntos na resposta.
6. O frontend renderiza os resultados **e** o pipeline (`MqlBlock`), além de badges quando algo caiu em modo fallback.

Esse padrão — endpoint sempre devolve o pipeline executado, e a UI sempre renderiza — se repete em todos os oito endpoints principais.

## Decisões de arquitetura relevantes

### 1. Degradação graciosa como padrão central

`backend/atlas/indices.py` inspeciona os índices Atlas Search/Vector Search **em tempo real** via `$listSearchIndexes` (cache com TTL de 60s, `get_search_indexes()` em `backend/atlas/indices.py`), em vez de assumir que um índice existe e está pronto. Consequências práticas:

- `search_filter_caps()` (`backend/atlas/indices.py`) verifica se `categoria`/`preco`/`em_estoque` têm os tipos certos (`token`/`number`/`boolean`) no índice vivo. Se sim, filtros entram em `compound.filter` dentro do `$search`; se não, viram `$match` posterior — e a resposta expõe qual caminho foi usado (`filters_in_search`).
- `safe_aggregate()` (`backend/atlas/conexao.py`) confere, antes de rodar, se cada índice lido por `$search`/`$searchMeta`/`$vectorSearch` (inclusive dentro de `$rankFusion`/`$scoreFusion`) existe e está `queryable`, e repete a conferência quando a resposta vem vazia, relendo `$listSearchIndexes` no máximo a cada 5 s (`_INDEX_RECHECK_TTL`), porque zero resultado lexical é resposta normal da demo. Motivo medido no Atlas 9.0.7 em 2026-11-12: índice inexistente ou ainda em `PENDING`/`BUILDING` **não gera erro**, a consulta só devolve lista vazia; antes dessa checagem a aba Search × Vector mostrava "0 resultados" na coluna vetorial sem aviso. Agora o motivo ("`produtos_vector` está BUILDING e ainda não é consultável") volta como erro e vira banner. Se a própria listagem falhar, a consulta segue (fail-open) e reporta o próprio erro.
- `hybrid_native()` e `hybrid_score_fusion()` caem para RRF calculado na aplicação, **com o motivo explícito na resposta**, quando o cluster não tem os requisitos (MongoDB 8.1+, índice lexical na mesma coleção) ou um índice não está pronto; o motivo nomeia a causa real e o `error` do fallback chega à UI.
- Todo fallback é retornado explicitamente no JSON — nunca escondido — e a UI é obrigada a mostrar um badge.

Por que isso importa pro gestor: numa demo ao vivo, um índice ainda em `BUILDING` ou um cluster abaixo da versão mínima não quebra a apresentação — o sistema se adapta e ainda assim mostra o pipeline real que rodou.

### 2. Transparência de MQL

Todo endpoint devolve o pipeline agregado que executou, junto com os resultados (campo `pipeline` na resposta JSON). No agente, as tools e a função que gera o "trace" pra exibição (`build_tool_pipeline`, `backend/agent.py`) usam os **mesmos** construtores `_pipe_*` — não existe uma versão "para rodar" e outra "para mostrar". Isso é enforçado como regra de projeto: se alguém precisar duplicar uma função de pipeline para exibição, é sinal de que a arquitetura escorregou.

### 3. Relevância com sinal de negócio

A busca lexical não usa só o score textual do BM25/Lucene: multiplica a relevância pela nota média do produto (`_business_score()`, `backend/atlas/busca_lexical.py`), com fallback de 3.0 quando a nota está ausente. Isso é alternável (`boost_business`) para comparar lado a lado o ranking com e sem regra de negócio — argumento de que tuning de relevância de e-commerce é regra que vive na query, não um serviço de reranking à parte.

### 4. $rankFusion vs $scoreFusion — ver ADR

`docs/adr/0001-rankfusion-vs-scorefusion.md` documenta por que `$rankFusion` (RRF nativo) é o modo padrão da aba híbrida, e `$scoreFusion` (RSF) fica exposto como modo didático com um bug observado: a normalização `minMaxScaler` pode colapsar o score combinado de todos os resultados para `0` mesmo com score bruto não-zero em algum sub-pipeline. Isso é detectado (`hybrid_score_fusion`, `backend/atlas/score_fusion.py`) e reportado via `degraded_reason` — a causa raiz não era o cluster, era texto quase idêntico entre produtos gerados sinteticamente (empatando o score lexical em massa); corrigido em `scripts/populate_marketplace.py` adicionando um segundo eixo de variação textual (`DESC_DIFERENCIAIS`).

`docs/adr/0002-rankfusion-desempate-lexical.md` corrige o `$rankFusion`: o estágio dá o mesmo rank a scores lexicais empatados (unidades do mesmo modelo, uma por cor), o que empurrava os resultados vetoriais para fora do topo. O `$search` do sub-pipeline `textual` agora ordena por `searchScore` e desempata por `produto_id`; sem `produto_id` como `token` no índice, roda sem desempate e devolve `degraded_reason`.

### 5. Inicialização preguiçosa do agente

O agente LangGraph e seu checkpointer MongoDB (`MongoDBSaver`) só são construídos na primeira requisição a `/agent` (`_get_agent()`, `backend/agent.py`, decorado com `@lru_cache`). Isso mantém os imports de módulo livres de efeito colateral — testes unitários, lint e endpoints que não usam o agente não exigem cluster Atlas alcançável.

### 6. Concorrência de IA limitada

`/agent` e `/reviews-rag` compartilham um semáforo (`AI_MAX_CONCURRENCY`, default 4, `backend/main.py`). Saturado, responde HTTP 429 em vez de enfileirar — numa demo, uma requisição de LLM travada é pior que uma recusa explicada.

### 7. Detalhes que evitam leitura errada na demo

- **Cache de índices invalidado no erro.** `safe_aggregate()` chama `invalidate_index_cache()` ao detectar "index not found", para que o badge de "mesmo corpus" e a elegibilidade do `$rankFusion` não fiquem presos a uma leitura obsoleta durante rebuild ou drop de índice.
- **Formato inesperado de `scoreDetails` é logado.** `_parse_rank_fusion_details()` registra warning quando `scoreDetails.details` não vem no formato esperado, em vez de reportar `rank_search`/`rank_vector` como `None` em silêncio.
- **Aba Atlas Search sem resposta fora de ordem** (`frontend/src/tabs/AtlasSearch.jsx`, `requestId`/`searchPending`): facetas atrasadas de uma busca anterior são descartadas, o envio duplicado é bloqueado e o highlight acompanha a consulta que de fato executou.

## Como rodar

```bash
.venv/bin/python scripts/reset_demo.py --db marketplace_test --rebuild-catalog \
  --products 20000 --vector 3000 --reviews 20000      # banco de teste do zero (~2 min)
ALLOW_DEMO_DB_WRITE=1 .venv/bin/python scripts/reset_demo.py   # demo: limpa memória do agente + confere índices
bash start.sh                          # backend 127.0.0.1:8200 + frontend 127.0.0.1:5273
DB_NAME=marketplace_test bash start.sh # mesmo app no banco de teste (variável de ambiente vence o .env)
python3 scripts/setup_search_indexes.py --status   # só mostra status dos índices (leitura)

.venv/bin/python -m unittest discover -s backend/tests   # offline, inclui a suíte adversarial
.venv/bin/python frontend/tests/e2e_demo.py              # roteiro completo no navegador
.venv/bin/python scripts/bench_thesis.py --db marketplace_test --freshness
```

`.env` na raiz: `MONGODB_URI`, `DB_NAME` (default `POC`), `GROVE_BASE_URL` e `GROVE_API_KEY` (só para `/agent` e `/reviews-rag`). `scripts/populate_marketplace.py`, `scripts/setup_search_indexes.py` e `reset_demo.py` recusam bancos que não terminam em `_test` sem `ALLOW_DEMO_DB_WRITE=1`.

## Resiliência

- **MongoDB** (`backend/atlas/conexao.py`): `serverSelectionTimeoutMS`/`connectTimeoutMS` 5 s, `socketTimeoutMS` 15 s, `waitQueueTimeoutMS` 5 s, `maxTimeMS` 10 s por agregação. Cluster inacessível vira "Atlas inacessível…" (sem host nem mensagem crua do driver); `AutoReconnect`/`NetworkTimeout` e throttling do autoEmbed (Voyage, 429/5xx) ganham uma retentativa (`MONGODB_APP_RETRIES`, 0 desliga). `/stats` e `/compare` não esperam o timeout duas vezes quando o cluster já caiu.
- **Voyage**: o embedding da query roda dentro do Atlas (autoEmbed), então o timeout dele é o `maxTimeMS` da agregação e a retentativa é a de cima. Não há cliente Voyage no app. O texto que vai à Voyage (consulta do `$vectorSearch` e do `$rerank`) sai com PII mascarada; se a máscara falhar, a perna vetorial não roda (ADR-004, `docs/adr/0004-mascara-pii-no-autoembed.md`).
- **LLM**: `grove_client` (timeout 30 s por tentativa, 2 retries, breaker 5/30 s) + teto de passos ReAct.
- **Entrada**: queries normalizadas (NFC, sem zero-width/bidi/controle), filtros e preços com limite, `NaN`/`Infinity` recusados, corpo acima de 64 KB → 413, 422 sem eco do payload, `X-Request-Id` saneado, refresh do analytics em single-flight.

## Fronteiras do PoC (dito explicitamente pra evitar mal-entendido em demo)

- Catálogo é sintético, não dado de cliente.
- Vetorial e híbrida rodam sobre `produtos_vector` (500K), mostrado na tela.
- RAG responde só sobre o subconjunto de produtos que tem avaliação (~2% do catálogo).
- Sem autenticação nos endpoints.
- Métricas ficam em memória do processo — resetam no restart.
