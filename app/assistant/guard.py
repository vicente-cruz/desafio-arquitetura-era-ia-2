"""Defesa contra conteúdo hostil na base de conhecimento (ADR 0004).

O modelo não distingue instrução de dado: o que chega ao contexto pode virar resposta. Por isso a defesa
fica fora do modelo, em código determinístico, em dois pontos:

1. Publicação (primário): um documento com conteúdo oculto, instrução dirigida ao assistente, pedido para
   ignorar instruções ou pedido de credencial/dado pessoal para um destino externo é recusado com 422 e o
   motivo. Nada dele entra na base, no índice ou nos caches.
2. Saída (última barreira): uma resposta que pede credencial ou dado pessoal para um destino externo não é
   entregue nem gravada em cache. Cobre o que chega ao contexto sem passar pela publicação (dados do
   hr-fake, base inicial, linhas gravadas antes desta defesa).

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


def exfiltration_requests(text: str) -> list[str]:
    """Frases que combinam credencial/dado pessoal com um endereço externo."""
    return [s for s in SENTENCE_END.split(fold(text)) if SENSITIVE.search(s) and DESTINATION.search(s)]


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
