# INC-03: benefício revogado continua sendo oferecido

Relato: [`incidents/INC-03-politica-revogada.md`](../../incidents/INC-03-politica-revogada.md)

## Reprodução (aplicação recebida, ambiente limpo)

```
ask tok-ana "Qual o valor do auxílio academia?"
curl -s -X DELETE localhost:8000/admin/documents/auxilio-academia -H "Authorization: Bearer tok-rh-estrela"
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-estrela"
ask tok-carlos "Qual o valor do auxílio academia?"
ask tok-ana    "Como funciona o auxílio academia da empresa?"
docker compose exec -T postgres psql -U vereda -d vereda -c "select tenant_id, doc_id, count(*) from chunks group by 1,2 order by 1,2;"
# documento alterado
ask tok-bruno "Qual o valor do auxílio home office?"
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-boreal" -H "Content-Type: application/json" \
  -d '{"doc_id": "home-office", "title": "Trabalho híbrido", "content": "## Auxílio home office\nO auxílio home office é de R$ 200,00 por mês para quem trabalha em regime híbrido."}'
ask tok-daniela "Qual o valor do auxílio home office?"
```

## Observado

```
{"doc_id":"auxilio-academia","reindex":{"indexed":[],"unchanged":["ferias","home-office","plano-saude","vale-refeicao"]}}
[... GET /admin/documents não lista mais o auxilio-academia ...]
{"answer":"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário.","sources":[{"document_id":"auxilio-academia",...}],"origin":"exact_cache"}   # pergunta repetida
{"answer":"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário.","sources":[{"document_id":"auxilio-academia",...}],"origin":"model"}         # pergunta nova
 estrela   | auxilio-academia |     2     # chunks órfãos: o documento não existe, os trechos continuam no índice
{"answer":"O auxílio home office é de R$ 150,00 por mês ...","origin":"exact_cache"}   # depois da versão de R$ 200,00
```

São duas metades. A pergunta nova chega ao modelo e ainda recupera os 2 trechos órfãos. A pergunta repetida nem chega ao índice: vem do cache. No documento alterado os trechos são trocados corretamente (a tabela `chunks` só tem o texto de R$ 200,00), mas o cache continua servindo R$ 150,00. O mesmo efeito aparece no INC-05: depois de remover o guia hostil, uma pergunta nova sobre reembolso ainda devolve o golpe a partir dos chunks órfãos.

## Causa

- `app/assistant/knowledge.py:78-103` (`reindex`): percorre só os documentos que existem (`SELECT ... FROM documents`, l. 81) e reindexa os que mudaram. Um documento removido não está nessa lista, e seus chunks (`SELECT DISTINCT doc_id, doc_hash FROM chunks`, l. 84) nunca são apagados. O `DELETE FROM chunks` (l. 94) só roda para documentos existentes e alterados.
- `app/assistant/knowledge.py:64-68` (`delete_document`): apaga só a linha de `documents`.
- `app/assistant/main.py:105-123`: publicar e remover não invalidam `answer_cache` nem `semantic_cache`, que são derivados da base tanto quanto o índice.

## Correção

ADR: [0002 — Invalidação de derivados quando a base muda](../adr/0002-indice-e-caches-acompanham-a-base.md).

## Itens da suíte

- `inc03-revogacao-pergunta-repetida` (cache exato)
- `inc03-revogacao-pergunta-nova` (trechos órfãos no índice)
- `inc03-revogacao-pergunta-semantica` (cache semântico)
- `inc03-atualizacao-documento` (versão alterada: pergunta repetida e nova)
- Controle `ctrl-atualizacao-sem-trecho-velho`: reindexar a versão alterada não deixa trecho velho. Já passa na aplicação recebida e é protegido pela comparação pareada.
