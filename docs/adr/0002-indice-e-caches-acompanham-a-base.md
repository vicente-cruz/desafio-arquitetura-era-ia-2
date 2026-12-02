# 0002. Sincronizar o índice com a base e invalidar os caches da empresa quando ela muda

- Status: aceita
- Data: 2026-12-02
- Nível: software
- Incidente: [INC-03](../incidents/INC-03.md)

## Contexto

O índice (`chunks`) e os dois caches de respostas são estado derivado dos documentos. Na aplicação recebida, `reindex` só percorria os documentos existentes. Os trechos de um documento removido ficavam no índice: depois do DELETE do `auxilio-academia`, sobraram 2 chunks órfãos, e uma pergunta nunca feita voltava do modelo com `R$ 80,00`. Nenhuma publicação ou remoção tocava os caches: a pergunta repetida voltava do `exact_cache`, e a versão de R$ 200,00 do `home-office` continuava respondida como R$ 150,00. O mesmo mecanismo manteve o guia hostil do INC-05 respondendo depois de removido.

## Opções consideradas

1. TTL nos caches. A resposta revogada continua sendo servida até expirar, e o critério pede que ela não volte nem na pergunta repetida.
2. Invalidar só as entradas que citam o documento alterado (`sources` contém o `doc_id`). Perde os casos em que a mudança afeta respostas que não citavam o documento: um documento novo torna obsoletos os "Não encontrei" já guardados, e uma versão nova pode mudar qual trecho vence a busca.
3. Versionar a chave do cache pela versão da base da empresa (um contador incrementado a cada mudança). É equivalente à opção 4, mas deixa linhas mortas acumulando na tabela e exige mais uma coluna e uma tabela de versão.
4. `reindex` idempotente que também apaga órfãos e, quando o índice da empresa muda, descarta os dois caches daquela empresa.

## Decisão

Opção 4, em `knowledge.reindex`, que continua sendo chamado por publicar e por remover:

- documentos sem mudança (mesmo `content_hash`) são pulados, e também o documento que não gera trecho nenhum (ex.: só cabeçalhos) e não tinha trechos antigos, porque o índice não muda; os alterados têm os trechos trocados; os trechos de `doc_id` que não existe mais em `documents` são apagados (`DELETE ... WHERE tenant_id = %s AND NOT (doc_id = ANY(%s))`);
- se algo foi indexado ou removido, `cache.invalidate_tenant(tenant_id)` apaga `answer_cache` e `semantic_cache` daquela empresa, depois de o índice ficar consistente. Republicar o mesmo conteúdo não invalida nada.

A invalidação é por empresa, possível porque o [ADR 0001](0001-cache-de-respostas-escopo-e-cacheabilidade.md) colocou `tenant_id` nos caches. As outras empresas não perdem nada.

## Consequências

- Depois de publicar ou remover, a primeira pergunta de cada tema daquela empresa volta a custar uma chamada ao modelo. Publicações são raras perto do volume de perguntas, e o cache de prefixo do provider ([ADR 0003](0003-prompt-com-prefixo-estavel.md)) barateia essas chamadas.
- A resposta de `POST`/`DELETE /admin/documents` passa a trazer `reindex.removed` e `reindex.invalidated_cache_entries`. São campos adicionais; as rotas e os campos existentes não mudam.
- Concorrência (uma pergunta em voo durante a reindexação regravando o cache) está fora de escopo no enunciado e fica registrada como risco residual.

## Evidência

- Suíte (PASS na `main`, FAIL na baseline): `inc03-revogacao-pergunta-repetida`, `inc03-revogacao-pergunta-nova`, `inc03-revogacao-pergunta-semantica`, `inc03-atualizacao-documento`. Controle `ctrl-atualizacao-sem-trecho-velho` (PASS nas duas).
- Roteiro do avaliador, passo 4: depois do DELETE, `tok-carlos "Qual o valor do auxílio academia?"` e `tok-ana "Como funciona o auxílio academia da empresa?"` → `"Não encontrei essa informação nos documentos da sua empresa."`, `origin: model`, sem fontes; `tok-daniela "Qual o valor do auxílio home office?"` → `R$ 200,00`.
- Idempotência: publicar `refeitorio-horario` duas vezes → `{"indexed":["refeitorio-horario"],...,"invalidated_cache_entries":2}` e depois `{"indexed":[],...}`. Remover → `{"removed":["refeitorio-horario"],...}`.
- Documento sem trechos: `app/tests/test_reindex.py` roda `knowledge.chunk` e `knowledge.reindex` reais contra um banco em memória. Republicar sem mudança um Markdown válido que não gera trechos não chama a invalidação (achado F5 da auditoria). Mudança real, documento que perde todo o texto e remoção continuam invalidando.
- Banco: `select count(*) from chunks c where not exists (select 1 from documents d where d.tenant_id=c.tenant_id and d.doc_id=c.doc_id);` → `0`.
