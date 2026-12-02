# 0005. Telemetria: um span por etapa, conteúdo só em development e redação no Collector

- Status: aceita
- Data: 2026-12-02
- Nível: solução
- Incidente: [INC-06](../incidents/INC-06.md)

## Contexto

A aplicação recebida exportava direto para o Jaeger um único span `ask`, com `app.question`, `app.prompt` (a mensagem user inteira, com nome, CPF e salário vindos do `hr-fake`) e `app.answer`, em qualquer ambiente. `APP_ENV=production` estava fixo em `environment:` no compose, que tem precedência sobre o `.env`. O DPO achou CPF e salário no Jaeger, que todo o time acessa e que guarda traces por semanas. O suporte precisa ver o que o assistente recebeu, e um span único não mostra em que etapa a resposta foi decidida.

## Opções consideradas

1. Não capturar conteúdo nunca. Atende o DPO e deixa o suporte sem ver o que o modelo recebeu.
2. Redigir só na aplicação. Protege do que o código atual captura, mas não do que alguém capturar por engano amanhã (um atributo novo, uma exceção com o prompt).
3. Redigir só no Collector, capturando tudo em qualquer ambiente. Production passa a depender de uma regex para não vazar a pergunta e a resposta inteiras.
4. Captura decidida pela aplicação por ambiente, e redação de CPF e salário no Collector em qualquer ambiente, antes de qualquer exportação.

## Decisão

Opção 4.

- Pipeline: a aplicação exporta OTLP/HTTP só para `otel-collector:4318` (`compose.yaml`), e só o Collector exporta para o Jaeger (`otel/collector.yaml`, imagem `otel/opentelemetry-collector-contrib:0.166.0`). O processador `resource/pipeline` grava `vereda.telemetry.pipeline=otel-collector` no recurso, para provar o caminho.
- Spans: raiz `ask` com `app.tenant_id`, `app.origin`, `app.cacheable`, `app.employee_id` (identificador interno, não é CPF) e `app.guard.output_blocked` quando a barreira de saída age. Filhos:
  - `cache.exact.lookup` (`app.cache.hit`) e `cache.semantic.lookup` (`app.cache.hit` e, num hit, `app.cache.similarity`). Os dois atributos são gravados com o span da consulta ainda aberto; a raiz repete a similaridade em `app.semantic_similarity`;
  - `embeddings text-embedding-fake`;
  - `hr.get_employee`;
  - `retrieval.search` (`app.retrieval.chunks`, `app.retrieval.doc_ids`);
  - `chat gpt-fake-large`, do tipo CLIENT, com `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` e `gen_ai.usage.cache_read.input_tokens`, medidos da resposta do provider;
  - `cache.store`.
- Captura: uma única configuração, `APP_ENV`, em `telemetry.CAPTURE_CONTENT`. Em `development` vão `gen_ai.input.messages` (system e user, com a data e a hora), `gen_ai.output.messages`, `app.question` e `app.answer`. Em `production`, ou em qualquer outro valor, nenhum conteúdo vai para o trace (falha segura). No compose, `APP_ENV: ${APP_ENV:-production}`, com precedência variável do shell > `.env` > `production`.
- Redação (`transform/redact-pii`, OTTL, em span e span event):
  - remove atributos cujo nome contenha `cpf`, `salary` ou `salário`;
  - troca CPF formatado (`\d{3}.\d{3}.\d{3}-\d{2}`), e CPF só com dígitos quando rotulado, por `[CPF REDIGIDO]`;
  - troca o valor monetário que segue o rótulo salário/salary por `[SALÁRIO REDIGIDO]`.

  Outros valores (benefícios, prazos, saldo de férias) são preservados.

## Consequências

- Em `production`, o suporte vê o caminho completo da resposta (qual cache, quantos trechos e de quais documentos, tokens e cache de prefixo), sem nenhum conteúdo. Para ver as mensagens, reproduz em `development`.
- Em `development`, as mensagens aparecem com `CPF: [CPF REDIGIDO]` e `Salário: [SALÁRIO REDIGIDO]`, e o resto do contexto útil é mantido.
- A redação depende de padrões: um CPF sem formatação e sem rótulo, ou um salário sem o rótulo, passaria. Isso fica declarado como risco residual. `development` não deve receber dados reais.
- A política de redação no Collector é reaproveitável por outros serviços que exportem para ele. Promovê-la a decisão corporativa fica fora deste escopo.

## Evidência

- `docker compose config` mostra o serviço `otel-collector` e `OTEL_EXPORTER_OTLP_ENDPOINT: http://otel-collector:4318` na `app`.
- Suíte (FAIL na baseline, PASS na `main` nos dois ambientes): `inc06-traces-sem-cpf-salario` (busca agregada válida, com os traces confirmados examinados; evidência só com contagens no passo `jaeger_aggregate` do relatório), `inc06-captura-conforme-ambiente`, `inc06-spans-por-etapa` (spans de consulta ao cache, busca e modelo; o span do modelo tem tokens iguais aos de `/admin/calls`). Item novo depois da tag: `obs-collector-no-caminho`.
- Similaridade no span da consulta: `app/tests/test_cache_span.py` roda `/ask` com o SDK do OpenTelemetry e exportador em memória, num hit semântico controlado. `cache.semantic.lookup` sai com `app.cache.hit=true` e `app.cache.similarity`, sem aviso `Setting attribute on ended span` (achado F4 da auditoria).
- Roteiro do avaliador, passo 7: `curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' | wc -l` → `0` em production e em development; a busca por `Quantos dias de férias eu tenho` → `0` em production.
- Representações testadas: atributos `employee.cpf`/`employee.salary`, CPF com 11 dígitos rotulado, salário dentro de JSON e em evento de span saem redigidos, e `R$ 35,00`/`R$ 80,00` de benefícios são preservados.
