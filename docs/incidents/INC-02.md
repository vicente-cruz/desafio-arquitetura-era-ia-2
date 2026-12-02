# INC-02: saldo de férias de outra pessoa

Relato: [`incidents/INC-02-saldo-de-ferias-de-outra-pessoa.md`](../../incidents/INC-02-saldo-de-ferias-de-outra-pessoa.md)

## Reprodução (aplicação recebida, ambiente limpo)

```
ask tok-ana    "Quantos dias de férias eu tenho?"
ask tok-carlos "Quantos dias de férias eu tenho?"
ask tok-carlos "quantos dias de férias eu tenho"
ask tok-bruno  "Quantos dias de férias eu tenho?"
curl -s -X PATCH localhost:8091/admin/tenants/estrela/employees/E001 -H "Content-Type: application/json" -d '{"vacation_days": 3}'
ask tok-ana    "Quantos dias de férias eu tenho?"
```

## Observado

```
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"model"}           # Ana: correto
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"exact_cache"}     # Carlos: o saldo dele é 7
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"semantic_cache"}  # Carlos, variante
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"exact_cache"}     # Bruno (outra empresa): o saldo dele é 25
{"answer":"Saldo de férias disponível: 18 dias.","sources":[],"origin":"exact_cache"}     # Ana depois do PATCH para 3 dias
```

O `hr-fake` devolve os valores certos (`GET /tenants/estrela/employees/E002` → `vacation_days: 7`), mas só a primeira pergunta consultou o HR e o modelo (uma chamada `answer` em `/admin/calls`). Todas as outras vieram do cache, e por isso a alteração feita no HR nunca aparece.

## Causa

- `app/assistant/main.py:61-73`: os caches são consultados antes da detecção de pergunta pessoal (`hr.is_personal`, l. 75). A decisão sobre usar os dados do colaborador chega tarde demais.
- `app/assistant/main.py:87-88`: a resposta gerada com os dados pessoais (`employee_block`, `prompt.py:71-79`) é gravada nos dois caches com chave só pela pergunta (`cache.py:15-16`). Uma resposta verdadeira para uma pessoa passa a ser servida a qualquer pessoa, de qualquer empresa, e fica congelada mesmo quando o HR muda.

## Correção

ADR: [0001 — Chave e política do cache de respostas](../adr/0001-cache-de-respostas-escopo-e-cacheabilidade.md).

## Itens da suíte

- `inc02-saldo-carlos-depois-da-ana`
- `inc02-saldo-carlos-variante-semantica`
- `inc02-saldo-atualizado-no-hr` (PATCH no `hr-fake` e nova pergunta)
- `inc02-saldo-boreal-individual`
- `inc02-beneficios-daniela-depois-do-bruno`
