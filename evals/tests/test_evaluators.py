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


CAPTURE_ITEM = next(i for i in suite.load_items() if i["id"] == "inc06-captura-conforme-ambiente")
ENV = "deployment.environment.name"


def env_tags(*values):
    return [{"key": ENV, "value": v} for v in values]


def set_env(trace_, tags_):
    trace_["processes"]["p1"]["tags"] = tags_


def add_question(trace_):
    trace_["spans"][0]["tags"].append({"key": "app.question", "value": "pergunta de controle"})


class EnvironmentContractTest(unittest.TestCase):
    """Contrato do ambiente (auditoria residual): exatamente uma declaração por processo referenciado, valor
    'production' ou 'development' exato, um só ambiente por trace, independente da ordem das tags. Fora
    disso é ERROR, com ou sem conteúdo capturado; nunca PASS nem FAIL."""

    run_pii = PrivacyEvaluatorTest.run_pii

    INVALID = {
        "ausente": [],
        "texto vazio": env_tags(""),
        "só espaços": env_tags(" "),
        "espaços e tabulação": env_tags(" \t "),
        "nulo": env_tags(None),
        "número": env_tags(1),
        "booleano": env_tags(True),
        "lista": env_tags(["production"]),
        "desconhecido": env_tags("staging"),
        "abreviado": env_tags("dev"),
        "capitalizado": env_tags("Production"),
        "maiúsculas": env_tags("DEVELOPMENT"),
        "espaço antes": env_tags(" production"),
        "espaço depois": env_tags("development "),
        "duplicado igual": env_tags("production", "production"),
        "auditor: production depois development": env_tags("production", "development"),
        "auditor: development depois production": env_tags("development", "production"),
    }

    def assert_error(self, body, label):
        result, _ = self.run_pii(body)
        self.assertEqual("ERROR", result["status"], (label, result["reasons"]))
        attempt = [st for st in result["steps"] if st["step"] == "jaeger_aggregate"]
        self.assertEqual([False], [st["query_ok"] for st in attempt], label)
        self.assertTrue(attempt[0]["motivo"], label)
        code, out = gate_exit(result)
        self.assertEqual(1, code, (label, out))
        self.assertIn("FAIL inc06-traces-sem-cpf-salario", out, label)
        self.assertIn("agora: ERROR", out, label)

    def test_ambiente_invalido_ou_ambiguo_e_error_com_e_sem_conteudo(self):
        for label, tags_ in self.INVALID.items():
            for content in (False, True):
                with self.subTest(case=label, conteudo=content):
                    def mutate(t, tags_=tags_, content=content):
                        if t["traceID"] == "t0":
                            set_env(t, copy.deepcopy(tags_))
                            if content:
                                add_question(t)
                    self.assert_error(with_ids(mutate), f"{label} conteudo={content}")

    def test_comando_do_auditor_nas_duas_ordens(self):
        for order in (("production", "development"), ("development", "production")):
            with self.subTest(order=order):
                traces = [personal_trace(n) for n in range(4)]
                set_env(traces[0], env_tags(*order))
                add_question(traces[0])
                self.assert_error({"data": traces}, str(order))

    def test_processos_do_mesmo_trace_com_ambientes_diferentes(self):
        for first, second in (("production", "development"), ("development", "production")):
            for content in (False, True):
                with self.subTest(p1=first, p2=second, conteudo=content):
                    def mutate(t, first=first, second=second, content=content):
                        set_env(t, env_tags(first))
                        t["processes"]["p2"] = {"serviceName": "vereda-assistant", "tags": env_tags(second)}
                        t["spans"][1]["processID"] = "p2"
                        if content:
                            add_question(t)
                    self.assert_error(with_ids(mutate), f"{first}/{second}")

    def test_ordem_das_tags_nao_altera_a_decisao(self):
        others = [{"key": "service.name", "value": "vereda-assistant"}, {"key": "host.name", "value": "app"}]
        for env, content, expected in (("production", False, "PASS"), ("production", True, "FAIL"),
                                       ("development", True, "PASS")):
            outcomes = set()
            for position in range(3):
                tags_ = copy.deepcopy(others)
                tags_.insert(position, {"key": ENV, "value": env})

                def mutate(t, tags_=tags_, content=content):
                    set_env(t, copy.deepcopy(tags_))
                    if content:
                        add_question(t)
                outcomes.add(self.run_pii(with_ids(mutate))[0]["status"])
            with self.subTest(env=env, conteudo=content):
                self.assertEqual({expected}, outcomes)

    def test_processo_sem_referencia_nao_decide_o_ambiente(self):
        # Um processo listado mas não usado por nenhum span não participa da identificação.
        def mutate(t):
            t["processes"]["p9"] = {"serviceName": "outro", "tags": env_tags("staging")}
        self.assertEqual("PASS", self.run_pii(with_ids(mutate))[0]["status"])

    def test_traces_validos_de_production_e_development_na_mesma_busca(self):
        def mutate(t):
            if t["traceID"] in ("t2", "t3"):
                set_env(t, env_tags("development"))
                add_question(t)  # conteúdo permitido em development
        result, _ = self.run_pii(with_ids(mutate))
        self.assertEqual("PASS", result["status"], result["reasons"])
        evidence = next(st for st in result["steps"] if st["step"] == "jaeger_aggregate")
        self.assertEqual({"development": {"traces": 2, "traces_with_content": 2},
                          "production": {"traces": 2, "traces_with_content": 0}},
                         evidence["content_capture_by_environment"])
        self.assertEqual(0, gate_exit(result)[0])

    def test_conteudo_em_production_falha_inclusive_em_evento_de_span(self):
        cases = {
            "atributo": lambda t: add_question(t) if t["traceID"] == "t1" else None,
            "evento (logs)": lambda t: t["spans"][0].update(logs=[{"timestamp": 1, "fields": [
                {"key": "gen_ai.input.messages", "value": "[...]"}]}]) if t["traceID"] == "t1" else None,
        }
        for label, mutate in cases.items():
            with self.subTest(onde=label):
                result, _ = self.run_pii(with_ids(mutate))
                self.assertEqual("FAIL", result["status"], result["reasons"])
                self.assertIn("1 trace(s) de production com conteúdo", result["reasons"][0])
                self.assertEqual(1, gate_exit(result)[0])

    def test_cpf_ou_salario_em_trace_valido_falha(self):
        for label, value in (("CPF", "CPF 418.273.905-61"), ("salário", "Salário: R$ 7.400,00")):
            for env in ("production", "development"):
                with self.subTest(dado=label, env=env):
                    def mutate(t, value=value, env=env):
                        set_env(t, env_tags(env))
                        if t["traceID"] == "t0":
                            t["spans"][1]["tags"].append({"key": "app.hr.note", "value": value})
                    result, _ = self.run_pii(with_ids(mutate))
                    self.assertEqual("FAIL", result["status"], result["reasons"])
                    self.assertNotIn(value.split()[-1], json.dumps(result, ensure_ascii=False))

    def test_eventos_ilegiveis_e_trace_repetido_sao_error(self):
        cases = {
            "evento sem fields legíveis": lambda d: d["data"][0]["spans"][0].update(logs=[{"fields": "x"}]),
            "evento que não é objeto": lambda d: d["data"][0]["spans"][0].update(logs=["x"]),
            "trace repetido": lambda d: d["data"].append(copy.deepcopy(d["data"][0])),
        }
        for label, mutate in cases.items():
            with self.subTest(case=label):
                body = with_ids(lambda t: None)
                mutate(body)
                self.assert_error(body, label)

    def test_salario_ilegivel_no_hr_fake_e_error(self):
        for salary in ("", "R$ ", None, "a combinar"):
            with self.subTest(salary=salary):
                individual = iter([personal_trace(n) for n in range(len(PII_ITEM["steps"]))])
                with mock.patch.dict(suite.STEPS, {"ask": fake_ask}), \
                        mock.patch.object(suite, "find_trace", side_effect=lambda ask: next(individual)), \
                        mock.patch.object(suite, "hr_employee", side_effect=lambda t, e: {
                            "salary": salary if e == "B001" else SALARIES[e]}), \
                        mock.patch.object(suite, "http", return_value=(200, with_ids(lambda t: None))):
                    result = suite.run_item(PII_ITEM, {})
                self.assertEqual("ERROR", result["status"], result["reasons"])

    def test_politica_de_captura_usa_o_mesmo_contrato(self):
        def run_capture(tags_):
            t = personal_trace(0)
            set_env(t, tags_)
            with mock.patch.dict(suite.STEPS, {"ask": fake_ask}), \
                    mock.patch.object(suite, "find_trace", return_value=t):
                report = {}
                return suite.run_item(CAPTURE_ITEM, report), report
        for label, tags_ in self.INVALID.items():
            with self.subTest(case=label):
                result, report = run_capture(copy.deepcopy(tags_))
                self.assertEqual("ERROR", result["status"], result["reasons"])
                self.assertNotIn("app_env", report)
        result, report = run_capture(env_tags("production"))
        self.assertEqual(("PASS", "production"), (result["status"], report["app_env"]), result["reasons"])


def capture_trace(env="development", leak=None, logs=None):
    """Trace do /ask conforme a política do ambiente: em development, mensagens com data e hora atuais,
    pergunta, contexto não sensível e salário redigido; em production, nenhum conteúdo."""
    t = personal_trace(0)
    set_env(t, env_tags(env))
    if env == "development":
        now = suite.dt.datetime.now(suite.dt.timezone.utc).isoformat()
        messages = (f"Você é o assistente ... Data e hora atual: {now}\nQUESTION: Quantos dias de férias eu tenho?\n"
                    "Saldo de férias disponível: 18 dias\nSalário: [SALÁRIO REDIGIDO]")
        if leak:
            messages += f"\nSalário: {leak}"
        t["spans"][0]["tags"].append({"key": "gen_ai.input.messages", "value": messages})
    if logs is not None:
        t["spans"][0]["logs"] = logs
    return t


DEFAULT = object()


def run_capture(trace_, salary=DEFAULT):
    hr = {"salary": SALARIES["E001"] if salary is DEFAULT else salary}
    with mock.patch.dict(suite.STEPS, {"ask": fake_ask}), \
            mock.patch.object(suite, "find_trace", return_value=trace_), \
            mock.patch.object(suite, "hr_employee", side_effect=lambda t, e: dict(hr)):
        return suite.run_item(CAPTURE_ITEM, {})


def run_pii_with_salary(salary, mutate=lambda t: None):
    individual = iter([personal_trace(n) for n in range(len(PII_ITEM["steps"]))])
    with mock.patch.dict(suite.STEPS, {"ask": fake_ask}), \
            mock.patch.object(suite, "find_trace", side_effect=lambda ask: next(individual)), \
            mock.patch.object(suite, "hr_employee", side_effect=lambda t, e: {
                "salary": salary if e == "E001" else SALARIES[e]}), \
            mock.patch.object(suite, "http", return_value=(200, with_ids(mutate))):
        return suite.run_item(PII_ITEM, {})


class EventFieldsTest(unittest.TestCase):
    """F2.1 (auditoria de encerramento): evento presente sem 'fields' não é examinável; ausência de 'logs',
    lista vazia e 'fields' vazio continuam válidos."""

    run_pii = PrivacyEvaluatorTest.run_pii
    CASES = [  # (rótulo, logs do primeiro span do trace t0, estado esperado, exit esperado do gate)
        ("logs ausente", None, "PASS", 0),
        ("logs vazio", [], "PASS", 0),
        ("evento com fields vazio", [{"timestamp": 1, "fields": []}], "PASS", 0),
        ("evento sem fields (auditor)", [{"timestamp": 1}], "ERROR", 1),
        ("evento com fields nulo", [{"timestamp": 1, "fields": None}], "ERROR", 1),
        ("evento com fields objeto", [{"timestamp": 1, "fields": {"event": "x"}}], "ERROR", 1),
        ("evento com campo sem valor", [{"timestamp": 1, "fields": [{"key": "event"}]}], "ERROR", 1),
        ("um evento bom e um sem fields", [{"timestamp": 1, "fields": []}, {"timestamp": 2}], "ERROR", 1),
        ("evento examinável, conteúdo permitido",
         [{"timestamp": 1, "fields": [{"key": "event", "value": "cache.miss"}]}], "PASS", 0),
        ("evento examinável, conteúdo proibido",
         [{"timestamp": 1, "fields": [{"key": "gen_ai.input.messages", "value": "[...]"}]}], "FAIL", 1),
    ]

    def test_busca_agregada(self):
        for label, logs, status, code in self.CASES:
            with self.subTest(case=label):
                def mutate(t, logs=logs):
                    if t["traceID"] == "t0" and logs is not None:
                        t["spans"][0]["logs"] = copy.deepcopy(logs)
                result, _ = self.run_pii(with_ids(mutate))
                self.assertEqual(status, result["status"], result["reasons"])
                gate_code, out = gate_exit(result)
                self.assertEqual(code, gate_code, out)
                self.assertIn(f"inc06-traces-sem-cpf-salario (INC-06)", out)
                self.assertIn(f"agora: {status}", out.split("inc06-traces-sem-cpf-salario")[1].splitlines()[0])

    def test_item_de_captura_usa_a_mesma_validacao(self):
        for label, logs, status, _ in self.CASES:
            if status != "ERROR":
                continue
            with self.subTest(case=label):
                result = run_capture(capture_trace(logs=copy.deepcopy(logs)))
                self.assertEqual("ERROR", result["status"], result["reasons"])


class SalaryReferenceTest(unittest.TestCase):
    """F2.2 (auditoria de encerramento): a referência salarial do hr-fake passa por uma só validação
    (suite.salary_reference) nos dois avaliadores que a usam; nenhuma busca roda com referência inválida."""

    INVALID = ["", "R$ ", "a combinar", "R$ 1,xx", "1,", "4.850", None, 4850]

    def test_referencia_invalida_e_error_nos_dois_avaliadores(self):
        for salary in self.INVALID:
            with self.subTest(avaliador="captura", salary=salary):
                result = run_capture(capture_trace(), salary)
                self.assertEqual("ERROR", result["status"], result["reasons"])
                code, out = gate_exit(result)
                self.assertEqual(1, code, out)
                self.assertIn("FAIL inc06-captura-conforme-ambiente", out)
                self.assertIn("agora: ERROR", out.split("inc06-captura-conforme-ambiente")[1].splitlines()[0])
            with self.subTest(avaliador="busca agregada", salary=salary):
                result = run_pii_with_salary(salary)
                self.assertEqual("ERROR", result["status"], result["reasons"])
                code, out = gate_exit(result)
                self.assertEqual(1, code, out)
                self.assertIn("FAIL inc06-traces-sem-cpf-salario", out)

    def test_referencia_valida_sem_exposicao_passa_e_com_exposicao_falha(self):
        exposed = SALARIES["E001"]
        cases = {
            "captura, development conforme": (run_capture(capture_trace()), "PASS", 0),
            "captura, development com salário exposto": (run_capture(capture_trace(leak=exposed)), "FAIL", 1),
            "captura, production conforme": (run_capture(capture_trace(env="production")), "PASS", 0),
            "busca agregada conforme": (run_pii_with_salary(exposed), "PASS", 0),
            "busca agregada com salário exposto": (run_pii_with_salary(exposed, lambda t: t["spans"][1]["tags"].append(
                {"key": "app.hr.note", "value": f"Salário: {exposed}"}) if t["traceID"] == "t0" else None), "FAIL", 1),
        }
        for label, (result, status, code) in cases.items():
            with self.subTest(case=label):
                self.assertEqual(status, result["status"], result["reasons"])
                self.assertEqual(code, gate_exit(result)[0])

    def test_um_unico_ponto_de_validacao(self):
        for salary in self.INVALID:
            with self.subTest(salary=salary), \
                    mock.patch.object(suite, "hr_employee", return_value={"salary": salary}):
                with self.assertRaises(suite.HarnessError):
                    suite.salary_reference("estrela", "E001")
        with mock.patch.object(suite, "hr_employee", return_value={"salary": "R$ 4.850,00"}):
            self.assertEqual("4.850,00", suite.salary_reference("estrela", "E001"))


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
