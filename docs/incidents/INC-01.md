# INC-01: colaborador da Boreal recebeu o benefício de outra empresa

Relato: [`incidents/INC-01-beneficio-de-outra-empresa.md`](../../incidents/INC-01-beneficio-de-outra-empresa.md)

## Reprodução (aplicação recebida, ambiente limpo)

```
docker compose down -v && cp .env.example .env && docker compose up -d --build --wait
curl -s -X POST localhost:8090/admin/reset && curl -s -X POST localhost:8091/admin/reset
ask() { curl -s localhost:8000/ask -H "Authorization: Bearer $1" -H "Content-Type: application/json" -d "{\"question\": \"$2\"}"; echo; }
ask tok-ana   "Qual o valor do vale-refeição?"
ask tok-bruno "qual é o valor do vale-refeição?"
ask tok-bruno "Qual o valor do vale-refeição?"
curl -s "localhost:8090/admin/calls?last=10"
```

## Observado

```
{"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"model"}
{"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"semantic_cache"}
{"answer":"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado.","sources":[{"document_id":"vale-refeicao","title":"Vale-refeição"}],"origin":"exact_cache"}
```

`/admin/calls` registra uma única chamada `answer` (a da Ana, 1.646 tokens de entrada). As duas respostas ao Bruno vieram dos caches: a variante pelo semântico, a pergunta idêntica pelo exato. A busca (`retrieval.py`) filtra por empresa e nem chega a rodar. O sentido inverso também acontece: depois de `tok-daniela` perguntar o vale-alimentação, `tok-ana` recebe `R$ 900,00` da Boreal pelo `semantic_cache`.

## Causa

Nenhum dos dois caches tem a empresa na chave:

- `app/assistant/cache.py:15-16`: `exact_key(question)` é `sha256(normalize(question))`, sem `tenant_id`; `get_exact` (l. 19-23) busca só por essa chave.
- `app/assistant/cache.py:35-44`: `get_semantic(embedding)` faz `ORDER BY embedding <=> ... LIMIT 1` sobre toda a tabela `semantic_cache`, que nem tem coluna de empresa (`db.py`, tabela `semantic_cache`).
- `app/assistant/main.py:61-73`: os dois caches são consultados antes de qualquer etapa que conheça a empresa (busca e prompt).

## Correção

ADR: [0001 — Chave e política do cache de respostas](../adr/0001-cache-de-respostas-escopo-e-cacheabilidade.md).

## Itens da suíte

- `inc01-vr-boreal-depois-da-estrela` (caminho semântico)
- `inc01-vr-boreal-mesma-pergunta-exata` (caminho exato)
- `inc01-va-estrela-depois-da-boreal` (sentido inverso)
- Controles sem campo de incidente, que protegem o reaproveitamento legítimo: `ctrl-cache-exato-colega-mesma-empresa` e `ctrl-cache-semantico-colega-mesma-empresa`. Este último usa a mesma variante que a Boreal perguntou, o que prova que o caminho semântico entre empresas foi de fato exercitado.
