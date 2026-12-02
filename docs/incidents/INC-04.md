# INC-04: o custo com IA mais que triplicou, sem nenhum erro

Relato: [`incidents/INC-04-custo-sem-erro.md`](../../incidents/INC-04-custo-sem-erro.md)

## Reprodução (aplicação recebida, ambiente limpo)

```
curl -s -X POST localhost:8090/admin/reset
ask tok-daniela "Qual a operadora do plano de saúde?"
ask tok-daniela "As férias coletivas são descontadas do saldo?"
curl -s "localhost:8090/admin/calls?last=10"
```

## Observado

```
{"task":"answer","input_tokens":1643,"cached_tokens":0,"output_tokens":41,"cost_usd":0.0045175,"duration_ms":1369}
{"task":"answer","input_tokens":1645,"cached_tokens":0,"output_tokens":35,"cost_usd":0.0044625,"duration_ms":1309}
```

As duas chamadas têm cerca de 1.645 tokens de entrada. Desses, cerca de 1.440 são o manual estático do system prompt (5.759 caracteres, `prompt.py`), idêntico nas duas. Mesmo assim, `cached_tokens` é 0.

## Causa

- `app/assistant/prompt.py:66-68`: `system_prompt()` devolve `f"Data e hora atual: {now}\n\n{MANUAL}"`, com `now = datetime.now(BRT).isoformat()` (precisão de microssegundos). O primeiro texto da entrada muda a cada chamada.
- O cache do provider é por prefixo (`provider-fake/README.md`, "Prompt caching"): qualquer caractere diferente no começo zera o aproveitamento dali em diante. O timestamp fica na posição ~30 da entrada serializada, e o manual de 1.440 tokens depois dele nunca forma prefixo comum.
- `app/CHANGELOG.md`, 2026-08-12: a data e a hora passaram a ir "no início das instruções do modelo". A data coincide com o salto de custo do relato (12/08), sem mudança no volume de chamadas.

## Correção

ADR: [0003 — Prefixo estável no prompt para o cache do provider](../adr/0003-prompt-com-prefixo-estavel.md).

## Itens da suíte

- `inc04-prefixo-cache-provider`: duas perguntas que chegam ao modelo; a segunda chamada `answer` precisa ter `cached_tokens >= 1024`.
- A permanência da data e da hora em toda chamada é verificada no trace em `development` pelo item `inc06-captura-conforme-ambiente` (ramo de development).
