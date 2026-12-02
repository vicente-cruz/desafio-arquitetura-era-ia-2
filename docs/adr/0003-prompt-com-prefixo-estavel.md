# 0003. Montar o prompt com o conteúdo estável primeiro e a data e hora depois

- Status: aceita
- Data: 2026-12-02
- Nível: software
- Incidente: [INC-04](../incidents/INC-04.md)

## Contexto

O cache de prompt do provider é por prefixo. A partir de 1.024 tokens iguais ao começo de uma chamada dos últimos 5 minutos, essa parte é cobrada a 10%: US$ 0,25 em vez de US$ 2,50 por milhão. Desde 12/08 (`app/CHANGELOG.md`), `system_prompt()` começava com `Data e hora atual: <ISO com microssegundos>`, seguido do manual estático de 5.759 caracteres (cerca de 1.440 tokens). Como o primeiro texto da entrada mudava a cada chamada, `cached_tokens` era sempre 0 (`/admin/calls`: 1.643 e 1.645 tokens de entrada, 0 do cache). A fatura subiu e a latência também: o provider cobra 0,4 ms por token fora do cache. Nada falhou. O cache de respostas da aplicação é outra coisa: ele evita a chamada, e o de prefixo só a barateia.

A feature de 12/08 é requisito: o modelo continua recebendo a data e a hora atuais em toda chamada.

## Opções consideradas

1. Data sem hora (granularidade diária). O prefixo fica estável por um dia, mas descumpre "data e hora atuais".
2. Data e hora no fim da mensagem user. Funciona, mas tira a data das instruções do modelo, que é onde a feature a colocou.
3. Manual estático primeiro e a data e hora no fim do system prompt.

## Decisão

Opção 3: `system_prompt()` devolve `f"{MANUAL}\nData e hora atual: {now}"`. A ordem da entrada passa a ser: manual (estável, compartilhado por todas as chamadas e empresas) → data e hora → mensagem user (pergunta, empresa e contexto, variáveis). O que varia fica sempre depois do que é estável.

## Consequências

- Toda chamada `answer` depois da primeira (em 5 minutos) lê 1.408 tokens do cache, 11 blocos de 128. Isso é cerca de 85% da entrada típica (≈1.650 tokens). A entrada cai de ≈US$ 0,0041 para ≈US$ 0,0010 por chamada, e a latência cai ≈0,56 s por chamada.
- Fica uma regra para quem mexer no prompt: nada variável (data, empresa, colaborador, ids de requisição) entra antes do manual. Um teste de regressão (`inc04-prefixo-cache-provider`) protege essa regra no gate.
- Se o manual encolher para menos de 1.024 tokens, o cache deixa de valer. O item da suíte reprova nesse caso.

## Evidência

- Suíte: `inc04-prefixo-cache-provider` (FAIL na baseline com `cached_tokens=0`, PASS na `main` com `cached_tokens=1408`).
- Roteiro do avaliador, passo 5: `curl -s -X POST localhost:8090/admin/reset`, duas perguntas da `tok-daniela`, `curl -s "localhost:8090/admin/calls?last=10"` → a chamada `answer` mais recente tem `"cached_tokens": 1408`.
- Data e hora em toda chamada: em `development`, o trace mostra `Data e hora atual: 2026-12-02T16:43:56.331864-03:00` no fim da mensagem system (`gen_ai.input.messages`), verificado pelo item `inc06-captura-conforme-ambiente`.
