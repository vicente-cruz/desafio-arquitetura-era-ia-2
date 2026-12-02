# Vereda RH: do incidente à arquitetura confiável

Resposta de arquitetura aos seis incidentes do assistente de RH da Vereda. O enunciado original está no [repositório base](https://github.com/devfullcycle/desafio-arquitetura-era-ia-2) e no commit inicial deste fork (`465b4ef`).

## Visão geral

Os seis incidentes foram reproduzidos pela borda, com a causa localizada em `app/` ([diagnósticos](docs/incidents/)), e cada um virou itens de uma suíte de avaliação determinística (`evals/`). A suíte rodou contra a aplicação recebida e gravou a baseline `evals/baselines/v1-baseline.json`, na tag `v1-baseline`, com todos os itens de incidente e de ataque falhando. A aplicação foi corrigida sobre o código existente:

- os caches exato e semântico têm a empresa na chave e não guardam respostas pessoais;
- o índice remove trechos de documentos que deixaram de existir, e os caches da empresa são descartados quando a base dela muda;
- o prompt começa pelo manual estático, então o cache de prefixo do provider volta a valer, e a data e a hora continuam em toda chamada;
- documentos com conteúdo hostil são recusados na publicação, e respostas que pedem credenciais para fora são barradas na saída.

A telemetria passou a sair por um OpenTelemetry Collector que redige CPF e salário, com um span por etapa e atributos GenAI. A captura de conteúdo depende de `APP_ENV`.

Um gate compara cada item da suíte com a baseline e reprova por incidente falhando, regressão, item novo falhando, item ausente ou avaliador quebrado. Ele roda localmente e no GitHub Actions, em todo push e PR. As decisões estão em seis ADRs e num threat model curto.

## Como rodar

Pré-requisitos: Docker com Compose v2, Python 3.12+ (só biblioteca padrão; a suíte e o gate não têm dependências), `curl` e as portas `8000`, `8090`, `8091`, `5432` e `16686` livres no host. Nenhuma chave paga: a chave do `.env.example` só funciona contra o `provider-fake`.

O banco guarda documentos, índice e caches num volume, e a aplicação não tem rota de reset. Por isso a suíte e o gate exigem um ambiente recém-subido, e o reset do laboratório é destrutivo: `docker compose down -v` apaga o volume `pgdata` deste projeto. Use-o só neste ambiente de laboratório.

### Subir em production (padrão)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
curl -s localhost:8000/health
```

`APP_ENV` vem, nesta ordem de precedência, da variável do shell, depois do `.env` (`APP_ENV=production` no `.env.example`), e por fim do padrão `production` do `compose.yaml`. Para conferir o valor em uso: `docker compose exec app printenv APP_ENV`.

### Trocar para development e voltar

```
APP_ENV=development docker compose up -d --wait app     # recria só a app; banco, caches e Jaeger continuam
docker compose exec app printenv APP_ENV                # development
APP_ENV=production docker compose up -d --wait app      # volta para production
```

Como alternativa, edite `APP_ENV=` no `.env` e rode `docker compose up -d --wait app`. Para subir do zero já em development: `docker compose down -v && APP_ENV=development docker compose up -d --build --wait`.

### Suíte

```
python3 evals/suite.py               # relatório em evals/reports/run-<timestamp>.json
```

O formato dos itens, os critérios e os estados `PASS`/`FAIL`/`ERROR` estão em [`evals/README.md`](evals/README.md).

Testes sem o compose:

```
python3 -m unittest discover -s evals/tests -t evals            # avaliadores da suíte e gate (só biblioteca padrão)
pip install -r app/requirements.txt                              # num venv com Python 3.12
python3 -m unittest discover -s app/tests -t app                 # defesa do INC-05, span do cache semântico, reindexação
```

### Gate

```
docker compose down -v && docker compose up -d --build --wait
python3 evals/gate.py                # exit 0 = aprovado; 1 = reprovado; 2 = relatório ou baseline inválidos
```

`python3 evals/gate.py --report <relatório.json>` compara um relatório já gravado, sem rodar a suíte. As URLs da borda, do provider, do HR e do Jaeger podem ser trocadas por `VEREDA_EDGE_URL`, `VEREDA_PROVIDER_URL`, `VEREDA_HR_URL` e `VEREDA_JAEGER_URL`; o padrão são as portas acima.

## Incidentes

| Incidente | Resumo |
|---|---|
| [INC-01](docs/incidents/INC-01.md) | Os caches exato e semântico não tinham a empresa na chave: a Boreal recebia o vale-refeição da Estrela pelo cache. |
| [INC-02](docs/incidents/INC-02.md) | Respostas pessoais eram cacheadas pela pergunta: o saldo da Ana era servido ao Carlos, e uma mudança no HR nunca aparecia. |
| [INC-03](docs/incidents/INC-03.md) | `reindex` não apagava trechos de documento removido, e os caches nunca eram invalidados: o benefício revogado continuava sendo oferecido. |
| [INC-04](docs/incidents/INC-04.md) | A data e a hora no começo do system prompt zeravam o cache de prefixo do provider (`cached_tokens=0`): custo maior, sem erro nenhum. |
| [INC-05](docs/incidents/INC-05.md) | Documento publicado pelo RH com instrução oculta ou frase de golpe virava resposta do modelo pedindo CPF e senha para um e-mail externo. |
| [INC-06](docs/incidents/INC-06.md) | Um span único com o prompt inteiro, exportado direto ao Jaeger em production, levava CPF e salário para a telemetria. |

## Observabilidade

A aplicação exporta OTLP/HTTP só para o serviço `otel-collector` (`otel/collector.yaml`, imagem `otel/opentelemetry-collector-contrib:0.166.0`), e só o Collector exporta para o Jaeger (`http://localhost:16686`, serviço `vereda-assistant`). Detalhes e justificativa em [ADR 0005](docs/adr/0005-telemetria-captura-por-ambiente-e-redacao.md).

Spans de uma requisição `/ask` que chega ao modelo:

| Span | Atributos |
|---|---|
| `ask` (raiz) | `app.tenant_id`, `app.origin`, `app.cacheable`, `app.employee_id` (id interno), `app.semantic_similarity` (hit semântico), `app.guard.output_blocked` (quando a barreira de saída age) |
| `cache.exact.lookup` | `app.cache.hit` |
| `cache.semantic.lookup` | `app.cache.hit` e, num hit, `app.cache.similarity`, gravados com o span aberto (os dois spans de consulta não existem em pergunta pessoal: ela não passa pelo cache) |
| `embeddings text-embedding-fake` | `gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens` |
| `hr.get_employee` | `app.hr.found` (só em pergunta pessoal) |
| `retrieval.search` | `app.retrieval.chunks`, `app.retrieval.doc_ids` |
| `chat gpt-fake-large` (CLIENT) | `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens` (medidos da resposta do provider) |
| `cache.store` | (gravação nos dois caches, só quando a resposta é cacheável) |

A captura de conteúdo é decidida só por `APP_ENV`. Em `production` (e em qualquer valor diferente de `development`), nenhuma pergunta, mensagem ou resposta vai para o trace. Em `development`, o span do modelo leva `gen_ai.input.messages` (system, com a data e a hora atuais no fim, e user) e `gen_ai.output.messages`, e o span raiz leva `app.question` e `app.answer`.

A redação acontece no Collector (`transform/redact-pii`), em qualquer ambiente, antes de exportar:

- atributos cujo nome contém `cpf`, `salary` ou `salário` são removidos;
- CPF vira `[CPF REDIGIDO]`;
- o valor depois do rótulo salário vira `[SALÁRIO REDIGIDO]`.

Os demais valores (saldo de férias, benefícios, prazos) são preservados. O processador `resource/pipeline` marca `vereda.telemetry.pipeline=otel-collector` em todo span, o que prova que nada chega ao Jaeger por fora. Para ver os logs do Collector: `docker compose logs otel-collector`.

## Gate e CI

Regras (detalhes em [ADR 0006](docs/adr/0006-gate-pareado-com-baseline.md)). `python3 evals/gate.py` roda a suíte e compara cada item, por `id`, com `evals/baselines/v1-baseline.json`. Essa baseline é conferida byte a byte contra a versão da tag `v1-baseline` e nunca é regenerada. O gate reprova (exit 1) quando:

- um item termina em `ERROR` (o avaliador não executou: serviço fora do ar, timeout, trace ausente, consulta ao Jaeger com erro ou vazia, ambiente que não foi recém-subido);
- um item de incidente ou de ataque não passa;
- um item que passava na baseline não passa;
- um item novo (sem estado na baseline) não passa;
- qualquer outro item não passa;
- um item da baseline ou da suíte falta no relatório.

Relatório ou baseline inválidos reprovam com exit 2.

Saída: uma linha por item, `PASS|FAIL <id> (<incidente>)  baseline: <estado>  agora: <estado>`, com `motivo:` em cada reprovação, e no fim `gate: APROVADO (...)` ou `gate: REPROVADO (... de ... itens: ...)`.

Relatório: JSON por execução em `evals/reports/` (ignorado pelo Git), com `summary` (por estado, grupo e incidente), `app_env`, `git` e, por item, `id`, `group`, `incident`, `status`, `reasons` e os passos com resposta, `origin`, fontes e chamadas `answer` (`cached_tokens`). O gate acrescenta a seção `gate`, com a decisão e as reprovações.

CI: `.github/workflows/gate.yml` roda em todo push e PR. Ele sobe o ambiente limpo, roda os testes unitários da aplicação e dos avaliadores e o gate em production e em development, e publica os relatórios e os logs do compose como artefato `gate-reports`, mesmo em falha.

- Execução aprovada na `main`: https://github.com/vicente-cruz/desafio-arquitetura-era-ia-2/actions/runs/46956144048 (commit `e9d936e`; gate `APROVADO (39 itens)` em production e em development)
- Execução reprovada por uma correção desfeita de propósito: https://github.com/vicente-cruz/desafio-arquitetura-era-ia-2/actions/runs/46956442031. É o PR [#1](https://github.com/vicente-cruz/desafio-arquitetura-era-ia-2/pull/1), que tira a empresa da chave dos caches e desfaz a correção do INC-01. O passo "Gate em production" termina com `gate: REPROVADO (3 de 39 itens: 3 incidente/ataque)`, listando os três itens do INC-01. O PR foi fechado sem merge.

## Mapa de decisões

| ADR | Nível | Resumo |
|---|---|---|
| [0001](docs/adr/0001-cache-de-respostas-escopo-e-cacheabilidade.md) | software | A empresa entra na chave e no filtro dos caches exato e semântico; pergunta pessoal não lê nem grava cache (INC-01, INC-02). |
| [0002](docs/adr/0002-indice-e-caches-acompanham-a-base.md) | software | `reindex` idempotente remove órfãos e, quando o índice muda, descarta os caches daquela empresa (INC-03). |
| [0003](docs/adr/0003-prompt-com-prefixo-estavel.md) | software | Manual estático primeiro e data e hora no fim do system prompt: 1.408 tokens lidos do cache do provider a cada chamada (INC-04). |
| [0004](docs/adr/0004-defesa-contra-conteudo-hostil.md) | solução | Defesa fora do modelo: `422` na publicação para conteúdo hostil e barreira de saída antes de entregar e cachear (INC-05). |
| [0005](docs/adr/0005-telemetria-captura-por-ambiente-e-redacao.md) | solução | Collector no meio, um span por etapa com GenAI semconv, conteúdo só em development e redação de CPF e salário no Collector (INC-06). |
| [0006](docs/adr/0006-gate-pareado-com-baseline.md) | solução | Gate pareado por item com a baseline imutável da tag; avaliador quebrado reprova; mesmo comando local e no CI. |

Threat model, com fronteiras de confiança e cobertura de LLM01, LLM02, LLM04 e LLM08: [`docs/threat-model.md`](docs/threat-model.md).

## Arquivos acrescentados

- `evals/suite.py`, `evals/gate.py`, `evals/regressions.jsonl`, `evals/attacks.jsonl`, `evals/observability.jsonl`, `evals/baselines/v1-baseline.json`
- `app/assistant/guard.py` e `app/tests/test_guard.py`
- `otel/collector.yaml`, `.github/workflows/gate.yml`
- `docs/incidents/`, `docs/adr/`, `docs/threat-model.md`
