# Changelog

## Unreleased

- Remove código sem uso: `rerank_query_text`. Sem mudança de comportamento.
- Máscara mínima de PII (clone sem a `pov-shared`) cobre também CNPJ e celular; antes só e-mail e CPF.
- UI: KPIs da aba Analytics quebram linha em 360 px; o botão "copiar" do MQL só anuncia "copiado" quando a cópia aconteceu (sem permissão, gerava erro não tratado).
- Refatoração: `backend/atlas.py` (1.281 linhas) virou o pacote `backend/atlas/` com nove submódulos (`conexao`, `indices`, `analitica`, `vizinhos`, `avaliacoes`, `busca_lexical`, `comparacao`, `rank_fusion`, `score_fusion`), todos abaixo de 220 linhas. `import atlas` e a leitura `atlas.X` seguem iguais e o OpenAPI é idêntico byte a byte; atribuir no pacote levanta erro apontando o dono, então os testes e o `eval/run_quality.py --sem-mascara` trocam no submódulo dono. `conexao.py` carrega o `.env` da raiz dois níveis acima. Validado no cluster: unittest 123, E2E 23/23 (agente e RAG via Grove), eval de qualidade igual à última execução boa (híbrido recall@5 0,9231, MRR 0,8462) e bench da tese com frescor.
- Máscara de PII em todo texto enviado à Voyage: a `query` de cada `$vectorSearch` (autoEmbed) e o `$rerank` levam o texto mascarado, visível no MQL e sinalizado por `embed_query_masked` e badge; falha da máscara não envia nada à Voyage ([ADR-004](docs/adr/0004-mascara-pii-no-autoembed.md)). Eval validado igual antes e depois.
- Eval: gabarito rascunho `eval/golden_rascunho.json` (26 consultas: sinônimo, digitação, atributo + categoria, inglês, unidade, PII; sem rótulo humano), `--gabarito rascunho`, `--sem-mascara` para o A/B e alvo fora do catálogo vira erro.
- Índice de busca ausente ou ainda não consultável deixa de virar "0 resultados" silencioso: `safe_aggregate` confere `$listSearchIndexes` (antes e diante de resposta vazia) e devolve o motivo, que a UI mostra em banner. Medido no Atlas 9.0.7: `$search`/`$vectorSearch`/`$searchMeta` com índice inexistente não geram erro.
- Fallback de `$rankFusion`/`$scoreFusion` nomeia a causa real (índice lexical em construção, índice não consultável) e repassa o erro do RRF de fallback.
- `$rerank` opcional após o `$rankFusion` (`POST /hybrid-native` com `rerank: true`, checkbox na aba Híbrida), com volta ao `$rankFusion` puro se o cluster recusar ([ADR-003](docs/adr/0003-rerank-opcional-apos-rankfusion.md)).
- Eval de qualidade: modo `hybrid_rerank`, deltas rerank − híbrido, latência p50 por modo, erro de índice contado como erro.

- Reorganização: `populate_marketplace.py` e `setup_search_indexes.py` saíram da raiz para `scripts/`; imports, testes e docs ajustados.
- Atualiza dependências compatíveis e pisos de segurança; alinha metadados de versão entre aplicação e frontend.

## 1.2.0 (2026-10-09)

- Catalog mirror: `backend/catalog_sync.py` keeps `produtos_vector` in step with `produtos` through a change stream in the API process (insert/replace/update upserted by `produto_id`, deletes propagated, resume token in `catalog_sync_state`, `CATALOG_SYNC=0` to revert). A product inserted in `produtos` now reaches `$vectorSearch`.
- `scripts/reset_demo.py --rebuild-catalog` pauses the mirror and skips the seed's writes; every reset enables pre-images on `produtos` and the `produto_id` index on `produtos_vector`. The `$sample` copy keeps the source `_id`.
- `scripts/bench_thesis.py --freshness` also measures the mirror path (copy, `$vectorSearch`, delete).
- README and briefing: the two-collection catalog and its sync are described as they are; the thesis no longer says "no sync".
- `pov-shared` 0.2.1 (editable).

## 1.1.0 (2026-10-06)

- UI: layout MongoDB 2026 "Dark Stage v4" (tokens mais escuros, Special Gothic / Source Code Pro locais, motivos de escada e grade, movimento escalonado).
- LLM only through the Grove gateway (`grove_client` from `pov-shared`): retry, circuit breaker and model fallback on by default; default model `claude-sonnet-5-5`; no fallback to a personal key.
- MongoDB: readable "Atlas unreachable" errors, one retry for transient and autoEmbed/Voyage throttling errors, faster degraded `/stats`.
- Agent: PII masked before the model, checkpoint and trace; injection heuristic; ReAct step limit; dedicated checkpoint collections with a 30-day TTL; trace and token metrics scoped to the current turn.
- Review RAG: reviews that look like prompt injection stay out of the prompt and are flagged in the UI.
- Optional Langfuse tracing (v2, fail-open, after PII masking).
- API hardening: normalized and bounded inputs, `NaN`/`Infinity` refused (used to cause a 500), 64 KB body limit, 422 without payload echo, sanitized `X-Request-Id`, single-flight analytics.
- `scripts/reset_demo.py`: one guarded, idempotent reset (agent memory, catalog, synonyms, search indexes, READY wait, smoke). Seeders refuse non-`_test` databases without `ALLOW_DEMO_DB_WRITE=1`.
- `scripts/bench_thesis.py`: measured freshness (one insert to `$search`/`$vectorSearch`) and native vs. application hybrid latency.
- Adversarial unit suite and Playwright end-to-end walkthrough; axios 1.20 (npm audit 0).

## 1.0.0 (2026-09-30)

First public release.

- Repository rebuilt with a clean, single-commit history.
- English README and repository description, with screenshots captured against a real Atlas cluster.
- MIT license.
- Internal notes, presentation decks, test-output snapshots, and tooling configuration removed from the repository.
