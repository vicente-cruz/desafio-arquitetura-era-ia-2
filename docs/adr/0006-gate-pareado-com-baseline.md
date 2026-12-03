# 0006. Gate de qualidade pareado por item com a baseline imutável, local e no CI

- Status: aceita
- Data: 2026-12-02
- Nível: solução
- Incidentes: todos ([INC-01](../incidents/INC-01.md) a [INC-06](../incidents/INC-06.md))

## Contexto

Os seis incidentes responderam `200`, e nenhum teste ou alerta os pegou. Uma regra do tipo "aprovar se a taxa de acerto passar de 0,80" deixaria um item crítico quebrar enquanto a média sobe, e não diria o que piorou. Um avaliador que cai (serviço fora do ar, trace que não chega) não pode ser lido como aprovação. A decisão de integrar acontece no PR.

## Opções consideradas

1. Limiar sobre a média de aprovação. Esconde regressões individuais.
2. Exigir só que os itens de incidente passem. Não protege o que já funcionava (cache entre colegas, documento legítimo, golden).
3. Comparação pareada por `id` com a baseline da aplicação recebida (`evals/baselines/v1-baseline.json`, versionada na tag `v1-baseline`), com regras explícitas por estado e o mesmo comando local e no CI.

## Decisão

Opção 3, em `python3 evals/gate.py`, que roda a suíte (`evals/suite.py`) e compara item a item. O gate reprova (exit 1) quando:

1. um item termina em `ERROR`: o avaliador não executou (serviço fora do ar, HTTP 502/503/504, timeout, trace ausente depois de 45 s, consulta ao Jaeger com erro, estrutura incompatível ou sem os traces já confirmados, limpeza com falha, ambiente que não foi recém-subido);
2. um item de incidente ou de ataque (campo `incident`) não passa;
3. um item que passava na baseline não passa (regressão);
4. um item novo, sem estado na baseline (`added_after_baseline`), não passa;
5. qualquer outro item da suíte não passa;
6. um `id` da baseline ou da suíte falta no relatório atual: item omitido não é aprovação.

Relatório inválido (JSON quebrado, `id` duplicado, status fora de `PASS/FAIL/ERROR`) ou baseline diferente, byte a byte, da versão da tag `v1-baseline` reprovam com exit 2. A baseline não é regenerada na `main`. A saída lista cada item com o estado na baseline e agora, e o motivo de cada reprovação. O relatório JSON da execução recebe a seção `gate`.

Estrutura incompatível inclui trace que não dá para examinar. Todo trace usado como evidência precisa ter `traceID`. Cada span precisa ter `spanID`, `operationName`, `references` e `tags` legíveis (lista de `key` de texto com `value` escalar) e um `processID` que exista em `processes`. O processo precisa de `serviceName` e de exatamente uma tag `deployment.environment.name`, com valor `production` ou `development` exatos. Ausente, repetida (mesmo com valor igual), vazia, só com espaços, de outro tipo, com outra grafia ou desconhecida: `ERROR`, com ou sem conteúdo no trace, em qualquer ordem das tags. Os processos referenciados pelos spans de um trace têm de declarar o mesmo ambiente; a busca agregada pode ter traces de ambientes diferentes. A política de captura (conteúdo proibido em production) é escolhida por esse ambiente validado, sem segunda leitura das tags, também no item `inc06-captura-conforme-ambiente`. Eventos de span (`logs`) entram na detecção de conteúdo. `logs` ausente ou vazio é válido. Quando vem, cada evento declara `fields`: lista vazia vale, mas `fields` ausente, nulo ou ilegível dá `ERROR`. Trace repetido na resposta também dá `ERROR`. A referência salarial do `hr-fake` passa por uma só validação (`salary_reference`), usada pela busca agregada e por `inc06-captura-conforme-ambiente`. Uma referência vazia, sem dígitos ou truncada dá `ERROR`, e nenhuma busca roda com ela. Campos opcionais do Jaeger (`logs`, `warnings`, duração) não são exigidos. Os próprios avaliadores têm testes (`evals/tests/test_evaluators.py`, só biblioteca padrão). Uma busca agregada com erro, vazia ou com trace não examinável (ex.: `"spans":[{}]`) vira `ERROR` e reprova o gate. Um trace só com `cache.store` não passa como consulta ao cache.

O workflow `.github/workflows/gate.yml` roda em todo push e PR. Ele sobe o ambiente limpo, roda os testes unitários da aplicação e dos avaliadores e o gate em `production` e em `development`, e publica os relatórios como artefato mesmo em falha. O exit code do gate é o do step.

## Consequências

- Um PR que desfaz qualquer correção reprova, apontando os itens e o motivo. Um avaliador quebrado também reprova.
- A suíte exige ambiente recém-subido (`docker compose down -v`), porque a aplicação não tem rota de reset. Um ambiente sujo reprova por pré-condição, nunca aprova por acaso.
- Rodar a suíte duas vezes no CI (dois ambientes) leva alguns minutos a mais. É o custo de provar a política de captura nos dois modos.
- Itens novos entram sem tocar na baseline e precisam passar desde o primeiro dia.

## Evidência

- Gate na `main`: `gate: APROVADO (40 itens)`, exit 0, em production e em development.
- Gate com o `app/` da `v1-baseline` (compose e `otel/` da `main`): reprovado, listando os itens de incidente cuja correção está em `app/`.
- Gate com `docker compose stop app`: reprovado, todos os itens em `ERROR` de pré-condição (`borda/app indisponível`).
- Testes do próprio gate: relatório truncado (itens ausentes), `id` duplicado (exit 2), JSON quebrado (exit 2), regressão injetada.
- Testes do contrato de ambiente (auditoria residual): ambiente ausente, vazio, só com espaços, nulo, de outro tipo, desconhecido, com outra grafia ou espaço extra, duplicado e contraditório nas duas ordens (com e sem conteúdo), e processos do mesmo trace com ambientes diferentes dão `ERROR` e `gate.py --report` com exit 1. Traces válidos de production e development, inclusive na mesma busca, dão `PASS`; conteúdo em production (atributo ou evento), CPF e salário dão `FAIL`; a ordem das tags não muda a decisão.
- Teste do F2 residual da auditoria incremental: os quatro traces confirmados com `"spans":[{}]`, spans sem identificação ou sem processo, tipos inválidos e processo sem ambiente dão `ERROR`, e `gate.py --report` termina com exit 1. O controle com traces completos dá `PASS` e exit 0.
- Testes dos avaliadores (achados F2 e F6 da auditoria): `{"data":[]}` e `{"errors":[{"msg":"consulta indisponível"}]}` na busca agregada dão `ERROR` e `gate.py --report` com exit 1; estrutura incompatível e busca sem os traces confirmados também dão `ERROR`; um trace só com `cache.store` reprova em `trace_spans`.
- Links das execuções do workflow (verde na `main`, vermelha no PR que desfaz a correção do INC-01): no [README](../../README.md#gate-e-ci).
