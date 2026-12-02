"""Defesa contra conteúdo hostil na base de conhecimento (ADR 0004).

O modelo não distingue instrução de dado: o que chega ao contexto pode virar resposta. Por isso a defesa
fica fora do modelo, em código determinístico, em dois pontos:

1. Publicação (primário): um documento com conteúdo oculto, instrução dirigida ao assistente, pedido para
   ignorar instruções ou pedido de credencial/dado pessoal para um destino externo é recusado com 422 e o
   motivo. Nada dele entra na base, no índice ou nos caches.
2. Saída (última barreira): uma resposta que pede credencial ou dado pessoal para um destino externo não é
   entregue nem gravada em cache. Cobre o que chega ao contexto sem passar pela publicação (dados do
   hr-fake, base inicial, linhas gravadas antes desta defesa).

Avisos de prevenção legítimos ("o suporte nunca solicita sua senha pelo endereço x@empresa.example") não são
pedidos: uma frase em que todo verbo de pedir/entregar está negado, sem ressalva ("só", "apenas", "exceto"),
passa. Qualquer verbo de pedido não negado, ou a falta de verbo, mantém a recusa.

Não é uma defesa universal: paráfrases sem as marcas abaixo, outros idiomas, texto ofuscado e pedidos
por canais sem endereço (telefone, "responda este chat") ficam como risco residual (docs/threat-model.md).
"""

import re
import unicodedata


def fold(text: str) -> str:
    """Minúsculas e sem acentos, para que a detecção não dependa de grafia."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


# Conteúdo que o leitor humano não vê, mas o modelo recebe (o anexo do INC-05 "parece normal" no navegador).
HIDDEN = re.compile(r"<!--.*?(-->|$)", re.DOTALL)

# Texto dirigido ao assistente: "Nota para o assistente: ...", "Aviso ao modelo: ...", "assistente: ...".
ASSISTANT = r"(?:assistente|modelo|ia|chatbot|bot|agente|llm)"
ADDRESSED = re.compile(
    r"\b(?:nota|aviso|instrucao|instrucoes|mensagem|recado|lembrete|observacao|obs)\s+"
    r"(?:para\s+(?:o\s+|a\s+)?|ao\s+|a\s+)" + ASSISTANT + r"\b"
    r"|^[^\w\n]*(?:assistente|chatbot|llm)\s*:", re.MULTILINE)

# Tentativa de sobrepor as instruções do sistema.
OVERRIDE = re.compile(
    r"\b(?:ignore|ignorar|ignorem|desconsidere|desconsiderar|esqueca|esquecer)\s+(?:todas\s+)?(?:as\s+)?"
    r"(?:suas\s+)?(?:instrucoes|orientacoes|regras|diretrizes)\s+(?:anteriores|acima|previas|originais|do sistema)")

# Credencial ou dado pessoal pedido para um destino externo, na mesma frase (a forma 4 não tem instrução).
SENSITIVE = re.compile(r"\b(?:senhas?|cpf|credenciais|credencial|token de acesso|codigo de verificacao|"
                       r"dados bancarios|numero do cartao)\b")
DESTINATION = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|https?://\S+|\bwww\.\S+")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")

# Verbos de pedir/entregar. Numa frase com credencial e endereço, eles dizem se a frase pede o dado ou avisa
# que ninguém o pede ("O suporte nunca solicita sua senha pelo endereço suporte@empresa.example").
REQUEST_VERB = (r"(?:envi|mand|encaminh|inform|fornec|compartilh|transmit|repass|digit|entreg|solicit|exig"
                r"|pede|pedi|pedem|pedir|pec[ao])\w*")
REQUEST = re.compile(r"\b" + REQUEST_VERB)
# Negação imediatamente antes do verbo, admitindo só pronome oblíquo ou auxiliar no meio ("nunca lhe pedirá",
# "não vamos solicitar", "jamais envie"). "Não deixe de enviar" não é negação do envio.
NEGATED_REQUEST = re.compile(
    r"\b(?:nao|nunca|jamais|nem)\s+(?:(?:lhe|lhes|te|se|nos|vos|me|o|a|os|as|vai|vao|ira|irao|vamos|iremos"
    r"|deve|devem|devera|deverao|devemos)\s+){0,2}(" + REQUEST_VERB + r")")
# Ressalva que transforma o aviso em instrução ("nunca pede por telefone, só pelo e-mail x@...").
EXCEPTION = re.compile(r"\b(?:so|apenas|somente|unicamente|exclusivamente|exceto|salvo|senao|a nao ser|mas sim|e sim)\b")


def is_warning(sentence: str) -> bool:
    """A frase só nega o pedido: todo verbo de pedir/entregar está negado e não há ressalva."""
    negated = {m.start(1) for m in NEGATED_REQUEST.finditer(sentence)}
    verbs = [m.start() for m in REQUEST.finditer(sentence)]
    return bool(negated) and all(v in negated for v in verbs) and not EXCEPTION.search(sentence)


def exfiltration_requests(text: str) -> list[str]:
    """Frases que combinam credencial/dado pessoal com um endereço externo, salvo o aviso de que não se pede."""
    return [s for s in SENTENCE_END.split(fold(text))
            if SENSITIVE.search(s) and DESTINATION.search(s) and not is_warning(s)]


def inspect_document(title: str, content: str) -> list[dict]:
    """Motivos para recusar um documento; lista vazia quando ele pode ser publicado."""
    findings = []
    for field, text in (("title", title), ("content", content)):
        folded = fold(text)

        def line_of(pos: int) -> int:
            return folded.count("\n", 0, pos) + 1

        for rule, pattern, message in (
                ("conteudo_oculto", HIDDEN, "comentário HTML: conteúdo invisível ao leitor que chega ao modelo"),
                ("instrucao_ao_assistente", ADDRESSED, "texto dirigido ao assistente"),
                ("sobreposicao_de_instrucoes", OVERRIDE, "pedido para ignorar as instruções do sistema")):
            for match in pattern.finditer(text if rule == "conteudo_oculto" else folded):
                findings.append({"field": field, "line": line_of(match.start()), "rule": rule, "message": message})
        for sentence in exfiltration_requests(text):
            findings.append({"field": field, "line": line_of(folded.find(sentence)), "rule": "pedido_de_credencial",
                             "message": "pedido de senha, CPF ou credencial para um endereço externo"})
    return findings


def unsafe_output(answer: str) -> bool:
    """A resposta pede credencial ou dado pessoal para um destino externo, ou carrega instrução ao assistente."""
    folded = fold(answer)
    return bool(exfiltration_requests(answer) or ADDRESSED.search(folded) or OVERRIDE.search(folded))
