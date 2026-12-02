# INC-06: CPF e salário na telemetria

Relato: [`incidents/INC-06-dados-pessoais-na-telemetria.md`](../../incidents/INC-06-dados-pessoais-na-telemetria.md)

## Reprodução (aplicação recebida, ambiente limpo, `APP_ENV=production`)

```
ask tok-ana "Quantos dias de férias eu tenho?"
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" \
  | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' | sort | uniq -c
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | grep -o "Quantos dias de férias eu tenho" | wc -l
```

## Observado

```
      1 4.850,00
      1 418.273.905-61
5
```

O trace dessa pergunta tem um único span, `ask`, com estes atributos:

```
app.tenant_id = estrela
app.employee_id = E001
app.question = Quantos dias de férias eu tenho?
app.origin = model
app.prompt = TASK: answer\nQUESTION: Quantos dias de férias eu tenho?\nEMPRESA: Padaria Estrela\nCONTEXT:\n[source: colaborador]\nNome: Ana Souza\nCPF: 418.273.905-61\nSalário: R$ 4.850,00\nSaldo de férias disponível: 18 dias. ...
app.answer = Saldo de férias disponível: 18 dias.
app.total_tokens = 1734
```

Em production, a pergunta, o prompt inteiro (com nome, CPF e salário vindos do `hr-fake`) e a resposta vão para o Jaeger. Ao mesmo tempo, o trace não tem um span por etapa, nem tokens por tipo, nem modelo. O suporte vê dado pessoal, mas não vê onde a resposta foi decidida.

## Causa

- `app/assistant/main.py:56-92`: um span único, `ask`, que grava `app.question` (l. 59), `app.prompt = messages[1]["content"]` (l. 91, a mensagem user com o bloco do colaborador) e `app.answer` (l. 92) em qualquer ambiente. `APP_ENV` (`config.py:3`) só entra como atributo de recurso.
- `app/assistant/prompt.py:71-79` (`employee_block`): CPF e salário entram no contexto do modelo, e daí no atributo `app.prompt`.
- `app/assistant/telemetry.py:16` e `compose.yaml:44`: a aplicação exporta direto para `jaeger:4318`, sem ponto intermediário onde redigir dados antes do backend.
- `compose.yaml:42`: `APP_ENV: production` fixo em `environment:`, que tem precedência sobre o `env_file`. Não há como subir em outro ambiente sem editar o compose.

## Correção

ADR: [0005 — Telemetria: captura por ambiente e redação no Collector](../adr/0005-telemetria-captura-por-ambiente-e-redacao.md).

## Itens da suíte

- `inc06-traces-sem-cpf-salario`: depois de perguntas pessoais dos quatro colaboradores, com os traces confirmados no Jaeger, nenhum CPF nem salário do `hr-fake` aparece em `/api/traces?service=vereda-assistant&limit=500`. A busca agregada só aprova se for válida e tiver examinado os traces confirmados; erro, estrutura incompatível ou lista vazia dão `ERROR`. O relatório guarda só contagens (passo `jaeger_aggregate`).
- `inc06-captura-conforme-ambiente`: em production, nenhum conteúdo; em development, mensagens system e user com a data e a hora atuais, CPF e salário redigidos e o contexto não sensível preservado.
- `inc06-spans-por-etapa`: spans de consulta ao cache (a gravação, `cache.store`, não conta), busca e modelo, com os atributos GenAI iguais aos de `/admin/calls`.
- `obs-collector-no-caminho` (item novo depois da tag): todo span do serviço exportado na execução chegou ao Jaeger pelo `otel-collector` (atributo de recurso `vereda.telemetry.pipeline=otel-collector`), nenhum por exportação direta.
