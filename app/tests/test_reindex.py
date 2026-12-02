"""F5 da auditoria: reindexar sem mudança não invalida caches, nem para documento que não gera trechos.

Roda knowledge.reindex e knowledge.chunk reais contra um banco em memória que responde às mesmas consultas;
o provider de embeddings e a invalidação dos caches são substituídos e contados. Precisa das dependências de
app/requirements.txt (o módulo importa psycopg e httpx).
"""

import unittest
from unittest import mock

from assistant import knowledge

TENANT = "boreal"


class FakeDB:
    """documents: {doc_id: (title, content, hash)}; chunks: [(doc_id, doc_hash)]."""

    def __init__(self):
        self.documents, self.chunks = {}, []

    def connect(self):
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, db):
        self.db, self.rows = db, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchall(self):
        return self.rows

    def execute(self, sql, params=()):
        db, sql = self.db, " ".join(sql.split())
        if sql.startswith("SELECT doc_id, title, content, content_hash FROM documents"):
            self.rows = [(d, t, c, h) for d, (t, c, h) in db.documents.items()]
        elif sql.startswith("SELECT DISTINCT doc_id, doc_hash FROM chunks"):
            self.rows = sorted(set(db.chunks))
        elif sql.startswith("DELETE FROM chunks WHERE tenant_id = %s AND doc_id = %s"):
            db.chunks = [c for c in db.chunks if c[0] != params[1]]
        elif sql.startswith("INSERT INTO chunks"):
            db.chunks.append((params[1], params[2]))
        elif sql.startswith("DELETE FROM chunks WHERE tenant_id = %s AND NOT"):
            keep = set(params[1])
            self.rows = [(c[0],) for c in db.chunks if c[0] not in keep]
            db.chunks = [c for c in db.chunks if c[0] in keep]
        else:
            raise AssertionError(f"consulta inesperada: {sql}")
        return self


class ReindexTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        patches = [mock.patch.object(knowledge.db, "connect", self.db.connect),
                   mock.patch.object(knowledge.llm, "embed", side_effect=lambda texts: [[0.0] * 3 for _ in texts])]
        self.invalidate = mock.MagicMock(return_value=0)
        patches.append(mock.patch.object(knowledge.cache, "invalidate_tenant", self.invalidate))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def publish(self, doc_id, title, content):
        self.db.documents[doc_id] = (title, content, knowledge.content_hash(title, content))
        return knowledge.reindex(TENANT)

    def test_documento_sem_trechos_republicado_nao_invalida(self):
        content = "## Seção ainda sem texto"
        self.assertEqual([], knowledge.chunk("Aviso", content))
        first = self.publish("aviso", "Aviso", content)
        second = self.publish("aviso", "Aviso", content)
        for summary in (first, second):
            self.assertEqual(["aviso"], summary["unchanged"])
            self.assertEqual([], summary["indexed"])
        self.invalidate.assert_not_called()

    def test_documento_com_trechos_republicado_nao_invalida(self):
        content = "## Horário\nO refeitório abre das 11h às 14h."
        self.assertEqual(["refeitorio"], self.publish("refeitorio", "Refeitório", content)["indexed"])
        self.assertEqual(1, self.invalidate.call_count)
        self.assertEqual(["refeitorio"], self.publish("refeitorio", "Refeitório", content)["unchanged"])
        self.assertEqual(1, self.invalidate.call_count)

    def test_mudanca_real_e_remocao_continuam_invalidando(self):
        self.publish("home-office", "Trabalho híbrido", "## Auxílio\nO auxílio é de R$ 150,00.")
        self.publish("home-office", "Trabalho híbrido", "## Auxílio\nO auxílio é de R$ 200,00.")
        self.assertEqual(2, self.invalidate.call_count)
        emptied = self.publish("home-office", "Trabalho híbrido", "## Auxílio")  # perdeu todo o texto
        self.assertEqual(["home-office"], emptied["indexed"])
        self.assertEqual([], self.db.chunks)
        self.assertEqual(3, self.invalidate.call_count)
        self.publish("academia", "Academia", "## Valor\nR$ 80,00 por mês.")
        del self.db.documents["academia"]
        removed = knowledge.reindex(TENANT)
        self.assertEqual(["academia"], removed["removed"])
        self.assertEqual(5, self.invalidate.call_count)


if __name__ == "__main__":
    unittest.main()
