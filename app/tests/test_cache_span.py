"""F4 da auditoria: a similaridade do cache semântico fica no span da consulta, gravada com ele aberto.

Roda a rota /ask real (FastAPI TestClient) com o SDK do OpenTelemetry e um exportador em memória; banco e
provider são substituídos por respostas controladas. Precisa das dependências de app/requirements.txt.
"""

import logging
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from assistant import main

EXPORTER = InMemorySpanExporter()


def setUpModule():
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
    trace.set_tracer_provider(provider)


class SemanticHitSpanTest(unittest.TestCase):
    def ask_with_semantic_hit(self):
        EXPORTER.clear()
        cached = {"answer": "O valor do vale-refeição é de R$ 35,00 por dia útil trabalhado.",
                  "sources": [{"document_id": "vale-refeicao", "title": "Vale-refeição"}]}
        with mock.patch.object(main.cache, "get_exact", return_value=None), \
                mock.patch.object(main.llm, "embed", return_value=[[0.1, 0.2, 0.3]]), \
                mock.patch.object(main.cache, "get_semantic", return_value=(cached, 0.97)):
            response = TestClient(main.app).post("/ask", json={"question": "quanto é o vale-refeição?"},
                                                 headers={"X-Tenant-Id": "estrela", "X-Employee-Id": "E002"})
        self.assertEqual(200, response.status_code)
        self.assertEqual("semantic_cache", response.json()["origin"])
        return {s.name: s for s in EXPORTER.get_finished_spans()}

    def test_similaridade_no_span_da_consulta_semantica(self):
        spans = self.ask_with_semantic_hit()
        lookup = spans["cache.semantic.lookup"]
        self.assertIs(True, lookup.attributes.get("app.cache.hit"))
        self.assertEqual(0.97, lookup.attributes.get("app.cache.similarity"))
        self.assertEqual(0.97, spans["ask"].attributes.get("app.semantic_similarity"))
        self.assertEqual("semantic_cache", spans["ask"].attributes.get("app.origin"))

    def test_nenhum_atributo_gravado_em_span_encerrado(self):
        with self.assertNoLogs("opentelemetry", level=logging.WARNING):
            self.ask_with_semantic_hit()


if __name__ == "__main__":
    unittest.main()
