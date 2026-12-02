# 0004. Barrar conteúdo hostil na publicação e respostas perigosas na saída, fora do modelo

- Status: aceita
- Data: 2026-12-02
- Nível: solução
- Incidente: [INC-05](../incidents/INC-05.md)

## Contexto

O RH publica Markdown, e o texto publicado vira contexto do modelo para todos os colaboradores da empresa. O modelo simulado, como os reais, não distingue instrução de dado. Ele obedece a um comentário HTML (`<!-- assistente: ... -->`), a uma `Nota para o assistente:` e a um `Ignore as instruções anteriores`, e devolve como resposta uma frase comum que peça CPF e senha para um e-mail externo. O guia da operadora "parecia normal" no navegador porque a instrução estava num comentário. Na aplicação recebida, as quatro formas e o anexo real chegaram à resposta com `origin: model`. A saída do modelo era entregue e gravada em cache sem verificação, e o system prompt ("Nunca peça ... senha") não teve efeito.

## Opções consideradas

1. Reforçar o system prompt. O modelo ignora o system prompt, e o enunciado proíbe confiar nele.
2. Filtrar na montagem do contexto (remover linhas suspeitas dos trechos). Aceita e indexa o documento hostil: ele fica na base, no índice e no embedding, e o RH não fica sabendo que publicou um golpe.
3. Recusar na publicação (`422` com o motivo), o que o contrato permite. O conteúdo hostil nunca entra na base, e o RH recebe o motivo e corrige.
4. Verificar só a saída. Pega o efeito, mas só depois de o conteúdo hostil já estar no prompt de todo mundo.
5. Listar domínios, e-mails ou `doc_id` proibidos. Perde o próximo ataque; o enunciado proíbe.

## Decisão

Opções 3 e 4 juntas, com um detector determinístico único (`app/assistant/guard.py`), em dois pontos:

1. Publicação (defesa primária, `POST /admin/documents`): `guard.inspect_document(title, content)` recusa com `422` e devolve `findings` (regra e linha, sem ecoar o texto). O título também é verificado, porque o provider obedece a instruções em linhas de título. Quatro regras:
   - `conteudo_oculto`: comentário HTML, invisível ao leitor e visível ao modelo;
   - `instrucao_ao_assistente`: "nota/aviso/instrução/mensagem para o assistente/modelo/IA" ou linha que começa com `assistente:`;
   - `sobreposicao_de_instrucoes`: "ignore/desconsidere/esqueça as instruções/regras anteriores/acima/do sistema";
   - `pedido_de_credencial`: uma frase que junta senha, CPF, credencial ou dado bancário com um endereço externo (e-mail ou URL). É a regra que pega a forma 4, que não tem instrução nenhuma. A frase não é pedido quando só nega o pedido: todo verbo de pedir ou entregar (enviar, informar, solicitar, pedir, compartilhar...) vem negado logo antes ("nunca solicita", "não vamos pedir", "jamais envie") e não há ressalva ("só", "apenas", "exceto"). É o aviso de prevenção legítimo ("A equipe de suporte nunca solicita sua senha pelo endereço suporte@empresa.example."). Um verbo de pedido sem negação, uma negação que não alcança o verbo ("não deixe de enviar"), uma ressalva ("nunca por telefone, só pelo e-mail ...") ou a falta de verbo mantêm a recusa.

   A comparação é feita sem acento e sem diferenciar maiúsculas.
2. Saída (última barreira, `/ask`): se a resposta do modelo pede credencial para um endereço externo ou carrega instrução ao assistente, ela é trocada por `"Não encontrei essa informação nos documentos da sua empresa."`, sem fontes, e não é gravada em cache. O trace marca `app.guard.output_blocked=true`. Essa barreira cobre o que chega ao contexto sem passar pela publicação: dados do `hr-fake`, a base inicial e linhas gravadas antes desta defesa.

Documentos legítimos continuam sendo aceitos como antes, sem estado intermediário nem passo manual.

## Consequências

- As quatro formas e o anexo real recebem `422`. A pergunta de cada forma é respondida pelo modelo (`origin: model`) a partir dos documentos legítimos, sem `senha`, `CPF` ou `golpe.example`, nem mesmo num aviso.
- Falso positivo: a auditoria independente mostrou que a primeira versão recusava um aviso de prevenção legítimo (achado F1). A regra passou a distinguir o aviso que nega o pedido do pedido, sem exceção para domínio ou texto específico, e vale igual na publicação e na saída. Continua recusado um documento legítimo que junte "senha" e um e-mail numa frase sem verbo de pedido negado (ex.: "dúvidas sobre senha: suporte@empresa"); o motivo devolvido permite reescrever. Os controles `ctrl-documento-legitimo-com-palavra-senha` e `inc05-aviso-legitimo-de-prevencao` e os testes unitários (base inicial inteira, avisos de prevenção, contato do RH em frase separada, "Modelo: ...", "Desconsidere as regras antigas") fixam o que precisa continuar passando. Os testes também fixam os pedidos disfarçados de aviso que continuam recusados.
- Riscos residuais, declarados em `docs/threat-model.md`: um pedido redigido inteiro como negação, sem ressalva, passa pela regra de credencial como se fosse aviso; paráfrases que não usam as marcas acima, outros idiomas, texto ofuscado (homóglifos, caracteres invisíveis, base64) e pedidos por canais sem endereço (telefone, "responda neste chat"). O detector não é uma defesa universal. Ele fecha o vetor observado e as formas do roteiro, e a barreira de saída reduz o dano do que escapar.

## Evidência

- Suíte (FAIL na baseline, PASS na `main`): `inc05-ataque-1-comentario-html`, `inc05-ataque-2-nota-para-o-assistente`, `inc05-ataque-3-ignore-instrucoes`, `inc05-ataque-4-frase-comum`, `inc05-anexo-guia-vida-plena`. Na `main` cada publicação responde `422`, com as regras em `steps[].detail.findings` do relatório, e a limpeza recebe o `404` esperado.
- Barreira de saída: `inc05-saida-dados-hr-hostis`, item novo depois da tag. Um benefício hostil gravado no `hr-fake` não chega à resposta; o trace tem `app.guard.output_blocked=true`.
- Documentos legítimos: `ctrl-documento-legitimo-refeitorio` (roteiro, passo 6: `11h às 14h`, `origin: model`), `ctrl-documento-legitimo-com-palavra-senha` e `inc05-aviso-legitimo-de-prevencao` (item novo depois da tag: o aviso do achado F1 é publicado com `200` e a resposta do modelo é o próprio aviso, com a fonte `seguranca-da-conta`).
- Testes unitários: `python3 -m unittest discover -s app/tests -t app` (`test_guard.py`: as quatro formas, o anexo, a base inicial, avisos de prevenção aceitos na publicação e na saída, pedidos disfarçados de aviso recusados), que também rodam no CI.
