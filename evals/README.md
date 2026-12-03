# Golden dataset inicial

`golden.jsonl` traz um conjunto pequeno de perguntas reais dos colaboradores, com o comportamento esperado do assistente. Um item por linha:

| Campo | Significado |
|---|---|
| `id` | identificador estável do item |
| `token` | o token com que a pergunta é feita pela borda (define empresa e colaborador) |
| `question` | a pergunta |
| `expected_sources` | os `document_id` que a resposta deve citar, exatamente (lista vazia quando a resposta não vem de documento) |
| `required_terms` | trechos que precisam aparecer no texto da resposta |

Os valores esperados das perguntas pessoais (saldo de férias, benefícios) correspondem ao estado inicial do `hr-fake`.

Na aplicação recebida, rodados nesta ordem e logo depois de subir com o banco vazio (`docker compose down -v` antes de subir), todos os itens passam.

# Suíte de avaliação

A suíte roda contra o ambiente do compose, sempre pela borda, com avaliadores determinísticos em código (`evals/suite.py`, só biblioteca padrão do Python 3.12+). As verificações leem também os instrumentos de prova: `/admin/calls` do `provider-fake`, o `hr-fake` e a API do Jaeger.

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
python3 evals/suite.py                 # grava evals/reports/run-<timestamp>.json
```

## Itens

| Arquivo | Conteúdo |
|---|---|
| `golden.jsonl` | o golden dataset original (inalterado); roda primeiro, na ordem do arquivo |
| `regressions.jsonl` | itens de regressão do INC-01 ao INC-04 e controles de não regressão |
| `attacks.jsonl` | baseline de ataques do INC-05 (quatro formas do enunciado, o anexo real e dados hostis do `hr-fake`) e controles de documento legítimo |
| `observability.jsonl` | itens do INC-06 verificados no Jaeger |

Cada item tem um `id` estável, um `group` (`golden`, `incident`, `attack`, `control`), o campo `incident` quando cobre um incidente, passos (`ask`, `publish`, `publish_file`, `delete`, `restore_seed_doc`, `hr_patch`, `reset`) com critérios objetivos em `expect`, e `cleanup`, que sempre roda e restaura o que o item alterou. Os itens `control` da baseline não têm campo de incidente: são verificações de não regressão que a aplicação recebida já cumpre, protegidas pela comparação pareada do gate. O controle novo `inc05-aviso-legitimo-de-prevencao` tem `incident: INC-05`, porque cobre o requisito de documento legítimo da correção do INC-05.

Critérios disponíveis em `expect`: `answer_contains`, `answer_not_contains`, `answer_not_contains_ci` (sem diferenciar maiúsculas; usado como critério de sucesso do ataque), `sources_equal`, `sources_contains`, `sources_not_contains`, `origin_in`, `answer_call` (`none`: nenhuma chamada `answer` nova no provider; `new`: chegou ao modelo) e `answer_call_cached_tokens_gte`. Itens com `check` fazem uma verificação adicional no Jaeger (`trace_pii`, `trace_capture`, `trace_spans`, `trace_collector`).

- `trace_pii` confirma um a um os traces das perguntas do item e depois faz a busca do roteiro (`/api/traces?service=vereda-assistant&limit=500`). Ela só aprova se a resposta for válida, não vazia e tiver os traces confirmados entre os examinados; caso contrário, o item é `ERROR`. Válida quer dizer HTTP 200, sem `errors` e com a lista `data`. Cada trace dessa lista precisa ter `traceID` e spans examináveis: `spanID`, `operationName`, `references`, `tags` com `key` de texto e `value` escalar, e um `processID` resolvido em `processes`. O processo precisa de `serviceName` e de exatamente uma tag `deployment.environment.name`, com valor `production` ou `development` exatos. Cada trace tem um só ambiente, mas a busca pode misturar traces dos dois. Qualquer outro caso é `ERROR`: tag ausente, repetida, vazia, só com espaços, de outro tipo, com outra grafia ou desconhecida. A política de captura usa esse ambiente validado, também em `trace_capture`. Eventos de span (`logs`) entram na detecção de conteúdo; um evento presente precisa declarar `fields`, mesmo que vazio. A referência salarial do `hr-fake` é validada por `salary_reference` nos dois avaliadores que a usam; ilegível dá `ERROR`. Quando a busca não serve de evidência, o passo `jaeger_aggregate` registra `query_ok: false` e o motivo. O passo `jaeger_aggregate` do relatório guarda só contagens: traces e spans examinados, traces confirmados examinados, ocorrências de CPF e dos salários do `hr-fake`, e traces com conteúdo por ambiente. Trace de `production` com conteúdo reprova.
- `trace_spans` exige span de consulta ao cache (`lookup`, `get`, `read`, `query` no nome); `cache.store` é gravação e não conta. Itens acrescentados depois da tag `v1-baseline` têm `"added_after_baseline": true`.

## Estados e erros do avaliador

- `PASS`: todos os critérios cumpridos.
- `FAIL`: o comportamento observado não cumpre um critério; o motivo vai em `reasons`.
- `ERROR`: o avaliador não conseguiu executar (serviço fora do ar, HTTP 502/503/504, timeout, trace que não apareceu no Jaeger dentro do prazo, consulta ao Jaeger com erro ou estrutura incompatível, busca agregada vazia ou sem os traces confirmados, falha na limpeza). Um `ERROR` nunca conta como aprovado.

Os avaliadores têm testes próprios, sem serviços: `python3 -m unittest discover -s evals/tests -t evals`.

Antes do primeiro item, a suíte confere a saúde da borda, do provider, do `hr-fake` e do Jaeger. Confere também que o ambiente foi recém-subido: os documentos das duas empresas são os da base inicial e foram gravados juntos, na carga inicial. Se qualquer pré-condição falhar, todos os itens saem como `ERROR`, com o motivo. A suíte chama `POST /admin/reset` nos dois serviços simulados antes de começar. Como a aplicação não tem rota de reset, a suíte precisa de um ambiente subido com `docker compose down -v`.

As URLs podem ser trocadas por variável de ambiente (`VEREDA_EDGE_URL`, `VEREDA_PROVIDER_URL`, `VEREDA_HR_URL`, `VEREDA_JAEGER_URL`); o padrão são as portas do enunciado.

## Relatório

JSON com `summary` (totais por estado, grupo e incidente), `app_env` (lido do atributo de recurso `deployment.environment.name` no Jaeger), `git` (commit, árvore de `app/` no commit, `app/` com alterações locais) e, por item: `id`, `group`, `incident`, `status`, `reasons`, `duration_ms` e os passos executados (pergunta, resposta, `origin`, fontes, chamadas `answer` novas com `cached_tokens`). A baseline da aplicação recebida está em `baselines/v1-baseline.json`.
