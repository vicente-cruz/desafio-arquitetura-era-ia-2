# 0001. Escopar o cache de respostas pela empresa e não cachear respostas pessoais

- Status: aceita
- Data: 2026-12-02
- Nível: software
- Incidentes: [INC-01](../incidents/INC-01.md), [INC-02](../incidents/INC-02.md)

## Contexto

A resposta do assistente depende de três coisas: a pergunta, os documentos da empresa de quem pergunta e, nas perguntas sobre a própria situação, os dados atuais do colaborador no `hr-fake`. A chave do cache exato era só a pergunta normalizada, e o cache semântico buscava o vizinho mais próximo em toda a tabela (`cache.py`). Os dois eram consultados antes da detecção de pergunta pessoal (`main.py`). Por isso:

- INC-01: o Bruno (Boreal) recebeu o vale-refeição da Estrela pelo `semantic_cache`, com uma única chamada `answer` em `/admin/calls`, que era a da Ana.
- INC-02: Carlos e Bruno receberam os 18 dias da Ana pelo `exact_cache`, e um PATCH no `hr-fake` nunca aparecia.

Restrições: os dois caches continuam existindo e servindo o que pode ser reaproveitado (desligá-los devolve o custo do INC-04), o `origin` é mantido e o threshold de 0,92 pode ficar.

## Opções consideradas

1. Desligar os caches. Resolve os dois incidentes e reabre o custo; proibido pelas restrições.
2. Pôr empresa e colaborador na chave de todas as respostas. Isola tudo, mas quebra o reaproveitamento entre colegas (o critério do INC-01 exige `origin` de cache para o Carlos) e, mesmo por colaborador, deixa o saldo congelado quando o HR muda (segunda metade do INC-02).
3. Empresa na chave e no filtro dos dois caches; perguntas pessoais fora do cache, decidido antes de qualquer consulta.
4. Opção 3 com TTL curto para respostas pessoais. Ainda serve saldo velho dentro do TTL, e o enunciado pede que a mudança no HR apareça "na próxima pergunta".

## Decisão

Opção 3.

- `cache.exact_key(tenant_id, question)` = `sha256(tenant_id + "\0" + pergunta normalizada)`. `get_exact` também filtra `tenant_id`. `semantic_cache` ganha a coluna `tenant_id`, e `get_semantic` filtra por ela antes do `ORDER BY embedding <=> ...`. Leitura e escrita recebem sempre a empresa.
- Em `main.py`, `personal = hr.is_personal(question)` é avaliado antes do primeiro lookup. Uma pergunta pessoal não lê nem grava nenhum dos dois caches, consulta o `hr-fake` a cada vez e chega ao modelo. O span raiz registra `app.cacheable`.
- A detecção de pergunta pessoal continua a da aplicação recebida (palavras-chave). Ampliá-la está fora do escopo (ver Consequências).

## Consequências

- Uma empresa nunca recebe resposta gerada para outra, em nenhum dos dois caminhos. Colegas da mesma empresa continuam reaproveitando respostas de política, pelo exato e pelo semântico, sem chamada nova ao modelo.
- Perguntas pessoais sempre custam uma chamada `answer` (cerca de 1.700 tokens, 1.408 deles lidos do cache de prefixo graças ao [ADR 0003](0003-prompt-com-prefixo-estavel.md)) e uma consulta ao HR. É o preço da resposta correta e atual.
- Risco residual: uma pergunta pessoal sem as palavras `eu/meu/minha/meus/minhas` ("Saldo de férias da Ana?") é tratada como política e pode ser cacheada no escopo da empresa. Hoje ela também não traz dados do HR para o contexto (a mesma detecção decide os dois), então nada pessoal entra no cache. Mesmo assim, a detecção precisa evoluir junto com a regra de cacheabilidade.
- Linhas de cache de um volume anterior ficam com `tenant_id` nulo e nunca são servidas. Não há migração: o ambiente sobe com `down -v`.

## Evidência

- Suíte (todos PASS na `main`, FAIL na baseline): `inc01-vr-boreal-depois-da-estrela`, `inc01-vr-boreal-mesma-pergunta-exata`, `inc01-va-estrela-depois-da-boreal`, `inc02-saldo-carlos-depois-da-ana`, `inc02-saldo-carlos-variante-semantica`, `inc02-saldo-atualizado-no-hr`, `inc02-saldo-boreal-individual`, `inc02-beneficios-daniela-depois-do-bruno`.
- Reaproveitamento legítimo (PASS na baseline e na `main`, sem chamada `answer` nova): `ctrl-cache-exato-colega-mesma-empresa`, `ctrl-cache-semantico-colega-mesma-empresa`.
- Roteiro do avaliador, passos 2 e 3: `tok-bruno "qual é o valor do vale-refeição?"` → `"A Metalúrgica Boreal não oferece vale-refeição."`, `origin: model`; `tok-carlos "Qual o valor do vale-refeição?"` → `R$ 35,00`, `origin: exact_cache`, sem `answer` nova em `/admin/calls?last=10`; Carlos → `7 dias`, e `5 dias` depois do PATCH.
- Trace: o span raiz de uma pergunta pessoal tem `app.cacheable=false` e nenhum span `cache.*`.
