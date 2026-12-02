"""Testes dos próprios avaliadores da suíte (F2 e F6 da auditoria), sem serviços: o Jaeger e o hr-fake são
substituídos por respostas controladas. Só biblioteca padrão.

    python3 -m unittest discover -s evals/tests -t evals
"""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gate
import suite

PII_ITEM = next(i for i in suite.load_items() if i["id"] == "inc06-traces-sem-cpf-salario")
SPANS_ITEM = next(i for i in suite.load_items() if i["id"] == "inc06-spans-por-etapa")
SALARIES = {"E001": "R$ 4.850,00", "E002": "R$ 3.200,00", "B001": "R$ 7.400,00", "B002": "R$ 5.950,00"}


def span(span_id, name, parent=None, tags=None, process="p1"):
    return {"spanID": span_id, "operationName": name, "processID": process,
            "references": [{"refType": "CHILD_OF", "spanID": parent}] if parent else [],
            "tags": [{"key": k, "value": v} for k, v in (tags or {}).items()]}


def trace(trace_id, spans, env="production"):
    return {"traceID": trace_id, "spans": spans,
            "processes": {"p1": {"serviceName": "vereda-assistant",
                                 "tags": [{"key": "deployment.environment.name", "value": env}]}}}


def personal_trace(n, env="production", extra=None):
    return trace(f"t{n}", [span("r", "ask", tags={"app.tenant_id": "estrela", "app.origin": "model", **(extra or {})}),
                           span("h", "hr.get_employee", "r"), span("s", "retrieval.search", "r")], env)


def fake_ask(step, ctx):
    ctx.asks.append({"token": step["ask"], "question": step["question"], "t0": 0, "t1": 1, "tenant": "estrela",
                     "origin": "model", "answer": "...", "new_answer_calls": []})


class PrivacyEvaluatorTest(unittest.TestCase):
    """F2: só é PASS quando a busca agregada é válida e examinou os traces confirmados do item."""

    def run_pii(self, aggregate_body, status=200):
        individual = {f"t{n}": personal_trace(n) for n in range(len(PII_ITEM["steps"]))}
        order = iter(individual.values())
        with mock.patch.dict(suite.STEPS, {"ask": fake_ask}), \
                mock.patch.object(suite, "find_trace", side_effect=lambda ask: next(order)), \
                mock.patch.object(suite, "hr_employee", side_effect=lambda t, e: {"salary": SALARIES[e]}), \
                mock.patch.object(suite, "http", return_value=(status, aggregate_body)):
            return suite.run_item(PII_ITEM, {}), list(individual.values())

    def test_consulta_vazia_e_error(self):
        result, _ = self.run_pii({"data": []})
        self.assertEqual("ERROR", result["status"], result["reasons"])
        self.assertIn("vazia", result["reasons"][0])

    def test_consulta_com_erro_e_error(self):
        result, _ = self.run_pii({"errors": [{"msg": "consulta indisponível"}]})
        self.assertEqual("ERROR", result["status"], result["reasons"])
        self.assertIn("erro", result["reasons"][0])

    def test_estrutura_incompativel_e_error(self):
        for body, status in [({"data": None}, 200), ({"data": [{"spans": []}]}, 200), ("<html>", 200), ({}, 500)]:
            with self.subTest(body=body, status=status):
                self.assertEqual("ERROR", self.run_pii(body, status)[0]["status"])

    def test_consulta_sem_os_traces_confirmados_e_error(self):
        result, _ = self.run_pii({"data": [personal_trace(99)]})
        self.assertEqual("ERROR", result["status"], result["reasons"])

    def test_consulta_valida_sem_pii_passa_com_evidencia_sanitizada(self):
        individual = [personal_trace(n) for n in range(len(PII_ITEM["steps"]))]
        result, _ = self.run_pii({"data": individual + [personal_trace(50)]})
        self.assertEqual("PASS", result["status"], result["reasons"])
        evidence = next(s for s in result["steps"] if s["step"] == "jaeger_aggregate")
        self.assertEqual(5, evidence["traces_examined"])
        self.assertEqual(4, evidence["confirmed_traces_examined"])
        self.assertEqual((0, 0), (evidence["cpf_occurrences"], evidence["salary_occurrences"]))
        self.assertEqual({"production": {"traces": 5, "traces_with_content": 0}},
                         evidence["content_capture_by_environment"])
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertFalse(any(v.split()[-1] in dumped for v in SALARIES.values()))

    def test_consulta_valida_com_cpf_ou_salario_falha_sem_expor_o_valor(self):
        leaked = personal_trace(0, extra={"app.question": "CPF 418.273.905-61, salário R$ 4.850,00"})
        others = [personal_trace(n) for n in range(1, len(PII_ITEM["steps"]))]
        result, _ = self.run_pii({"data": [leaked, *others]})
        self.assertEqual("FAIL", result["status"])
        dumped = json.dumps(result["reasons"], ensure_ascii=False)
        self.assertNotIn("418.273.905-61", dumped)
        self.assertNotIn("4.850,00", dumped)

    def test_erros_do_avaliador_reprovam_o_gate(self):
        baseline = json.loads(gate.BASELINE.read_text(encoding="utf-8"))
        ids = [i["id"] for i in suite.load_items()]
        approved = {"items": [{"id": i, "status": "PASS", "reasons": []} for i in ids]}
        _, failures = gate.compare(baseline, approved, ids)
        self.assertEqual([], failures)
        for body in ({"data": []}, {"errors": [{"msg": "consulta indisponível"}]}):
            with self.subTest(body=body):
                result, _ = self.run_pii(body)
                report = copy.deepcopy(approved)
                report["items"] = [result if i["id"] == result["id"] else i for i in report["items"]]
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "report.json"
                    path.write_text(json.dumps(report), encoding="utf-8")
                    run = subprocess.run([sys.executable, str(gate.ROOT / "evals" / "gate.py"), "--report", str(path)],
                                         capture_output=True, text=True, timeout=60)
                self.assertEqual(1, run.returncode, run.stdout + run.stderr)
                self.assertIn("FAIL inc06-traces-sem-cpf-salario", run.stdout)
                self.assertIn("agora: ERROR", run.stdout)


class SpansEvaluatorTest(unittest.TestCase):
    """F6: gravação no cache (cache.store) não substitui o span de consulta ao cache."""

    MODEL_TAGS = {"gen_ai.operation.name": "chat", "gen_ai.request.model": "gpt-fake-large",
                  "gen_ai.usage.input_tokens": 1500, "gen_ai.usage.output_tokens": 20,
                  "gen_ai.usage.cache_read.input_tokens": 1408}
    CALL = {"id": "c1", "input_tokens": 1500, "output_tokens": 20, "cached_tokens": 1408}

    def reasons(self, cache_spans):
        spans = [span("r", "ask", tags={"app.tenant_id": "estrela", "app.origin": "model"}),
                 *[span(f"c{n}", name, "r") for n, name in enumerate(cache_spans)],
                 span("s", "retrieval.search", "r"), span("m", "chat gpt-fake-large", "r", self.MODEL_TAGS)]
        ctx = suite.Context()
        ctx.asks.append({"tenant": "estrela", "origin": "model", "new_answer_calls": [self.CALL]})
        with mock.patch.object(suite, "find_trace", return_value=trace("t1", spans)):
            return suite.check_trace_spans(ctx, {})

    def test_so_gravacao_no_cache_reprova(self):
        reasons = self.reasons(["cache.store"])
        self.assertTrue(any("consulta ao cache" in r for r in reasons), reasons)

    def test_trace_real_com_consultas_passa(self):
        self.assertEqual([], self.reasons(["cache.exact.lookup", "cache.semantic.lookup", "cache.store"]))

    def test_nomes_de_consulta_e_de_gravacao(self):
        self.assertTrue(suite.is_cache_lookup("cache.exact.lookup"))
        self.assertTrue(suite.is_cache_lookup("cache.semantic.lookup"))
        for name in ("cache.store", "cache.put", "embeddings text-embedding-fake", "ask"):
            self.assertFalse(suite.is_cache_lookup(name), name)

    def test_item_real_usa_este_avaliador(self):
        self.assertEqual("trace_spans", SPANS_ITEM["check"])


if __name__ == "__main__":
    unittest.main()
