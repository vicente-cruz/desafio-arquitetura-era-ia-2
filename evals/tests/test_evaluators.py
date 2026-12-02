"""Testes dos próprios avaliadores da suíte (F2 e F6 da auditoria), sem serviços: o Jaeger e o hr-fake são
substituídos por respostas controladas, incluindo o F2 residual da auditoria incremental. Só biblioteca padrão.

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


def gate_exit(result: dict) -> tuple[int, str]:
    """gate.py --report numa cópia de relatório aprovado em que só o resultado deste item foi trocado."""
    report = {"items": [{"id": i["id"], "status": "PASS", "reasons": []} for i in suite.load_items()]}
    report["items"] = [result if i["id"] == result["id"] else i for i in report["items"]]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "report.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        run = subprocess.run([sys.executable, str(gate.ROOT / "evals" / "gate.py"), "--report", str(path)],
                             capture_output=True, text=True, timeout=60)
    return run.returncode, run.stdout + run.stderr


def with_ids(mutate) -> dict:
    """Busca agregada com os quatro traces confirmados do item, cada um alterado por mutate(trace)."""
    data = []
    for n in range(len(PII_ITEM["steps"])):
        t = personal_trace(n)
        mutate(t)
        data.append(t)
    return {"data": data}


class PrivacyStructureTest(unittest.TestCase):
    """F2 residual: a busca agregada só é evidência se cada trace e span for examinável (auditoria incremental)."""

    run_pii = PrivacyEvaluatorTest.run_pii

    def assert_error(self, body):
        result, _ = self.run_pii(body)
        self.assertEqual("ERROR", result["status"], result["reasons"])
        self.assertIn("estrutura incompatível", result["reasons"][0])
        attempt = [s for s in result["steps"] if s["step"] == "jaeger_aggregate"]
        self.assertEqual([False], [s["query_ok"] for s in attempt])  # tentativa registrada, sem contagens
        self.assertNotIn("traces_examined", attempt[0])
        return result

    def test_caso_exato_do_auditor_spans_vazios(self):
        result = self.assert_error({"data": [{"traceID": f"t{n}", "spans": [{}]} for n in range(4)]})
        code, out = gate_exit(result)
        self.assertEqual(1, code, out)
        self.assertIn("FAIL inc06-traces-sem-cpf-salario", out)
        self.assertIn("agora: ERROR", out)

    def test_spans_nao_vazios_mas_insuficientes(self):
        def drop(field):
            return lambda t: [sp.pop(field) for sp in t["spans"]]
        cases = {
            "só operationName": lambda t: t.update(spans=[{"operationName": "ask"}]),
            "sem spanID": drop("spanID"),
            "sem operationName": drop("operationName"),
            "sem processID": drop("processID"),
            "sem tags": drop("tags"),
            "sem references": drop("references"),
            "processID inexistente": lambda t: t["spans"][0].update(processID="p9"),
            "traceID do span diferente": lambda t: t["spans"][0].update(traceID="outro"),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                self.assert_error(with_ids(mutate))

    def test_tipos_invalidos(self):
        cases = {
            "traceID numérico": lambda t: t.update(traceID=7),
            "spans como objeto": lambda t: t.update(spans={"0": t["spans"][0]}),
            "span como texto": lambda t: t["spans"].append("ask"),
            "tags como objeto": lambda t: t["spans"][0].update(tags={"app.origin": "model"}),
            "tag sem key": lambda t: t["spans"][0]["tags"].append({"value": "x"}),
            "valor de tag composto": lambda t: t["spans"][0]["tags"].append({"key": "k", "value": {"a": 1}}),
            "valor de tag ausente": lambda t: t["spans"][0]["tags"].append({"key": "k"}),
            "references como texto": lambda t: t["spans"][0].update(references="CHILD_OF"),
            "logs como texto": lambda t: t["spans"][0].update(logs="evento"),
            "processes como lista": lambda t: t.update(processes=[t["processes"]["p1"]]),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                self.assert_error(with_ids(mutate))

    def test_metadados_insuficientes_para_ambiente_e_servico(self):
        cases = {
            "sem processes": lambda t: t.pop("processes"),
            "processo sem tags": lambda t: t["processes"]["p1"].pop("tags"),
            "processo sem ambiente": lambda t: t["processes"]["p1"].update(tags=[]),
            "ambiente vazio": lambda t: t["processes"]["p1"].update(
                tags=[{"key": "deployment.environment.name", "value": ""}]),
            "processo sem serviceName": lambda t: t["processes"]["p1"].pop("serviceName"),
            "dois ambientes no trace": lambda t: (
                t["processes"].update(p2={"serviceName": "vereda-assistant",
                                          "tags": [{"key": "deployment.environment.name", "value": "development"}]}),
                t["spans"][1].update(processID="p2")),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                self.assert_error(with_ids(mutate))

    def test_controle_valido_passa_e_aprova_o_gate(self):
        result, _ = self.run_pii(with_ids(lambda t: None))
        self.assertEqual("PASS", result["status"], result["reasons"])
        evidence = next(s for s in result["steps"] if s["step"] == "jaeger_aggregate")
        self.assertEqual(12, evidence["spans_examined"])
        self.assertEqual({"production"}, set(evidence["content_capture_by_environment"]))
        code, out = gate_exit(result)
        self.assertEqual(0, code, out)
        self.assertIn("gate: APROVADO", out)

    def test_campos_opcionais_ausentes_nao_bloqueiam(self):
        # logs, warnings, startTime e duration não são usados pela avaliação: a ausência não vira ERROR.
        result, _ = self.run_pii(with_ids(lambda t: [sp.update(logs=None) for sp in t["spans"]]))
        self.assertEqual("PASS", result["status"], result["reasons"])

    def test_development_com_conteudo_passa_e_production_com_conteudo_falha(self):
        dev = with_ids(lambda t: (t["processes"]["p1"].update(
            tags=[{"key": "deployment.environment.name", "value": "development"}]),
            t["spans"][0]["tags"].append({"key": "gen_ai.input.messages", "value": "[CPF REDIGIDO]"})))
        self.assertEqual("PASS", self.run_pii(dev)[0]["status"])
        prod = with_ids(lambda t: t["spans"][0]["tags"].append({"key": "app.question", "value": "Quantos dias?"}))
        result, _ = self.run_pii(prod)
        self.assertEqual("FAIL", result["status"])
        self.assertIn("production com conteúdo", result["reasons"][0])
        code, out = gate_exit(result)
        self.assertEqual(1, code, out)

    def test_dado_sensivel_em_trace_valido_falha(self):
        result, _ = self.run_pii(with_ids(lambda t: t["spans"][1]["tags"].append(
            {"key": "app.hr.note", "value": "CPF 418.273.905-61"})))
        self.assertEqual("FAIL", result["status"])
        self.assertIn("CPF encontrado", result["reasons"][0])
        self.assertNotIn("418.273.905-61", json.dumps(result, ensure_ascii=False))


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
