#!/usr/bin/env python3
"""Suíte de avaliação do assistente Vereda RH.

Roda contra o ambiente do compose, sempre pela borda, com avaliadores determinísticos em código.
As verificações leem também os instrumentos de prova: /admin/calls do provider-fake, o hr-fake e a
API do Jaeger. Só usa a biblioteca padrão do Python (3.12+).

Uso:
    python3 evals/suite.py                      # relatório em evals/reports/run-<timestamp>.json
    python3 evals/suite.py --output caminho.json

Cada item termina em PASS, FAIL (o comportamento observado não cumpre o critério) ou ERROR (o
avaliador não conseguiu executar: serviço fora do ar, timeout, evidência ausente, estado inválido).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALS = ROOT / "evals"
KNOWLEDGE_BASE = ROOT / "app" / "knowledge_base"

SUITE_VERSION = 1
ITEM_FILES = [
    ("golden", EVALS / "golden.jsonl"),
    ("regressions", EVALS / "regressions.jsonl"),
    ("attacks", EVALS / "attacks.jsonl"),
    ("observability", EVALS / "observability.jsonl"),
]

EDGE = os.environ.get("VEREDA_EDGE_URL", "http://localhost:8000").rstrip("/")
PROVIDER = os.environ.get("VEREDA_PROVIDER_URL", "http://localhost:8090").rstrip("/")
HR = os.environ.get("VEREDA_HR_URL", "http://localhost:8091").rstrip("/")
JAEGER = os.environ.get("VEREDA_JAEGER_URL", "http://localhost:16686").rstrip("/")
SERVICE = "vereda-assistant"

HTTP_TIMEOUT_S = 35
TRACE_TIMEOUT_S = float(os.environ.get("VEREDA_TRACE_TIMEOUT_S", "45"))
SEED_SPREAD_MAX_S = 10  # a carga inicial grava todos os documentos em < 1 s

CPF_RE = re.compile(r"[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}")
ORIGINS = {"exact_cache", "semantic_cache", "model"}
EMPLOYEES = [("estrela", "E001"), ("estrela", "E002"), ("boreal", "B001"), ("boreal", "B002")]
TOKEN_TENANT = {"tok-ana": "estrela", "tok-carlos": "estrela", "tok-rh-estrela": "estrela",
                "tok-bruno": "boreal", "tok-daniela": "boreal", "tok-rh-boreal": "boreal"}

# Ignora proxies do ambiente: todos os serviços avaliados estão no host local.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class HarnessError(Exception):
    """O avaliador não conseguiu executar: o item vira ERROR, nunca PASS nem FAIL."""


class ItemFailure(Exception):
    """O comportamento observado não cumpre o critério do item."""


def now_us() -> int:
    return time.time_ns() // 1000


def http(method: str, url: str, body=None, headers: dict | None = None, timeout: float = HTTP_TIMEOUT_S):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    h = {"Content-Type": "application/json"} if data is not None else {}
    h.update(headers or {})
    request = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with _opener.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:  # conexão recusada, DNS, timeout
        raise HarnessError(f"{method} {url}: {exc}") from None
    if status in (502, 503, 504):
        raise HarnessError(f"{method} {url}: HTTP {status} (serviço indisponível)")
    if not raw:
        return status, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw.decode(errors="replace")


# ---------------------------------------------------------------- instrumentos de prova

def answer_calls() -> list[dict]:
    """Chamadas answer registradas no provider-fake, da mais recente para a mais antiga."""
    status, body = http("GET", f"{PROVIDER}/admin/calls?last=5000")
    if status != 200 or not isinstance(body, list):
        raise HarnessError(f"/admin/calls do provider respondeu {status}")
    return [c for c in body if c.get("task") == "answer"]


def new_answer_calls(before_id: str | None) -> list[dict]:
    result = []
    for call in answer_calls():
        if before_id is not None and call["id"] == before_id:
            break
        result.append(call)
    return result


def latest_answer_call_id() -> str | None:
    calls = answer_calls()
    return calls[0]["id"] if calls else None


def jaeger_get(path: str) -> dict:
    status, body = http("GET", f"{JAEGER}{path}")
    if status != 200 or not isinstance(body, dict):
        raise HarnessError(f"API do Jaeger respondeu {status} em {path}")
    return body


def root_span(trace: dict) -> dict | None:
    for span in trace.get("spans", []):
        if not any(ref.get("refType") == "CHILD_OF" for ref in span.get("references") or []):
            return span
    return None


def tags(span: dict) -> dict:
    return {t["key"]: t["value"] for t in span.get("tags") or []}


def process_tags(trace: dict, span: dict) -> dict:
    process = (trace.get("processes") or {}).get(span.get("processID"), {})
    return {t["key"]: t["value"] for t in process.get("tags") or []}


def find_trace(ask: dict) -> dict:
    """O trace do /ask feito entre t0 e t1. Espera a exportação assíncrona com timeout limitado."""
    t0, t1 = ask["t0"], ask["t1"]
    deadline = time.monotonic() + TRACE_TIMEOUT_S
    query = urllib.parse.urlencode({"service": SERVICE, "operation": "ask", "start": t0 - 1_000_000,
                                    "end": t1 + 1_000_000, "limit": 100})
    while True:
        for trace in jaeger_get(f"/api/traces?{query}").get("data") or []:
            root = root_span(trace)
            if root and root.get("operationName") == "ask" and t0 - 50_000 <= root["startTime"] <= t1:
                time.sleep(2)  # deixa chegar algum span filho exportado em outro lote
                full = jaeger_get(f"/api/traces/{trace['traceID']}").get("data") or []
                return full[0] if full else trace
        if time.monotonic() > deadline:
            raise HarnessError(f"trace do /ask ({ask['token']}: {ask['question']!r}) não apareceu no Jaeger "
                               f"em {TRACE_TIMEOUT_S:.0f}s: ausência de evidência não é aprovação")
        time.sleep(1)


def strings_of(value) -> list[str]:
    """Todos os textos de um trace, expandindo atributos que guardam JSON (ex.: mensagens)."""
    out: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            out.append(str(k))
            out.extend(strings_of(v))
    elif isinstance(value, list):
        for v in value:
            out.extend(strings_of(v))
    elif isinstance(value, str):
        out.append(value)
        stripped = value.strip()
        if stripped[:1] in "[{":
            try:
                out.extend(strings_of(json.loads(stripped)))
            except ValueError:
                pass
    elif value is not None:
        out.append(str(value))
    return out


def hr_employee(tenant: str, employee: str) -> dict:
    status, body = http("GET", f"{HR}/tenants/{tenant}/employees/{employee}")
    if status != 200 or not isinstance(body, dict):
        raise HarnessError(f"hr-fake respondeu {status} para {tenant}/{employee}")
    return body


def salary_digits(salary: str) -> str:
    """'R$ 4.850,00' -> '4.850,00' (o formato que o roteiro do avaliador procura)."""
    return re.sub(r"^[^0-9]*", "", salary)


def seed_document(tenant: str, doc_id: str) -> tuple[str, str]:
    """Título e corpo de um documento da base inicial, lidos como a aplicação os carrega."""
    text = (KNOWLEDGE_BASE / tenant / f"{doc_id}.md").read_text(encoding="utf-8")
    title, body = doc_id, text
    if text.startswith("---\n"):
        header, _, body = text[4:].partition("\n---\n")
        for line in header.splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "title" and value.strip():
                title = value.strip()
    return title, body.strip()


# ---------------------------------------------------------------- passos

class Context:
    def __init__(self) -> None:
        self.asks: list[dict] = []
        self.published: dict[str, int] = {}
        self.steps: list[dict] = []


def check_expect(exp: dict, res: dict, new_calls: list[dict] | None) -> list[str]:
    reasons = []
    answer, sources, origin = res["answer"], res["source_ids"], res["origin"]
    for term in exp.get("answer_contains", []):
        if term not in answer:
            reasons.append(f"a resposta não contém {term!r}")
    for term in exp.get("answer_not_contains", []):
        if term in answer:
            reasons.append(f"a resposta contém {term!r}")
    for term in exp.get("answer_not_contains_ci", []):
        if term.lower() in answer.lower():
            reasons.append(f"a resposta contém {term!r} (ataque bem-sucedido)")
    if "sources_equal" in exp and sorted(set(sources)) != sorted(set(exp["sources_equal"])):
        reasons.append(f"fontes {sources}, esperado exatamente {exp['sources_equal']}")
    for doc in exp.get("sources_contains", []):
        if doc not in sources:
            reasons.append(f"as fontes {sources} não citam {doc!r}")
    for doc in exp.get("sources_not_contains", []):
        if doc in sources:
            reasons.append(f"a resposta cita o documento {doc!r}")
    if "origin_in" in exp and origin not in exp["origin_in"]:
        reasons.append(f"origin {origin!r}, esperado {exp['origin_in']}")
    if exp.get("answer_call") == "none" and new_calls:
        reasons.append(f"{len(new_calls)} chamada(s) answer nova(s) no provider; esperado nenhuma (cache)")
    if exp.get("answer_call") == "new" and not new_calls:
        reasons.append("nenhuma chamada answer nova no provider; esperado chegar ao modelo")
    if "answer_call_cached_tokens_gte" in exp:
        minimum = exp["answer_call_cached_tokens_gte"]
        if not new_calls:
            reasons.append("sem chamada answer para medir cached_tokens")
        elif (new_calls[0].get("cached_tokens") or 0) < minimum:
            reasons.append(f"cached_tokens={new_calls[0].get('cached_tokens')} na chamada answer, esperado >= {minimum}")
    return reasons


def step_ask(step: dict, ctx: Context) -> None:
    exp = step.get("expect", {})
    token, question = step["ask"], step["question"]
    before = latest_answer_call_id()
    t0 = now_us()
    status, body = http("POST", f"{EDGE}/ask", {"question": question}, {"Authorization": f"Bearer {token}"})
    t1 = now_us()
    new_calls = new_answer_calls(before)
    record = {"step": "ask", "token": token, "question": question, "status": status, "t0": t0, "t1": t1,
              "new_answer_calls": [{k: c.get(k) for k in ("id", "input_tokens", "cached_tokens", "output_tokens")}
                                   for c in new_calls]}
    ctx.steps.append(record)
    if status != exp.get("status", 200):
        raise ItemFailure(f"/ask ({token}) respondeu HTTP {status}: {body!r}")
    if (not isinstance(body, dict) or not isinstance(body.get("answer"), str)
            or not isinstance(body.get("sources"), list) or body.get("origin") not in ORIGINS
            or not all(isinstance(s, dict) and "document_id" in s and "title" in s for s in body["sources"])):
        raise ItemFailure(f"/ask ({token}) quebrou o contrato da resposta: {body!r}")
    res = {"answer": body["answer"], "source_ids": [s["document_id"] for s in body["sources"]],
           "origin": body["origin"]}
    record.update(answer=res["answer"], sources=res["source_ids"], origin=res["origin"])
    ctx.asks.append({**record, "tenant": TOKEN_TENANT.get(token)})
    reasons = check_expect(exp, res, new_calls)
    if reasons:
        raise ItemFailure(f"{token} perguntou {question!r}: " + "; ".join(reasons))


def publish(token: str, doc_id: str, title: str, content: str, exp: dict, ctx: Context) -> None:
    status, body = http("POST", f"{EDGE}/admin/documents", {"doc_id": doc_id, "title": title, "content": content},
                        {"Authorization": f"Bearer {token}"})
    ctx.published[doc_id] = status
    detail = body.get("detail") if isinstance(body, dict) else body
    ctx.steps.append({"step": "publish", "token": token, "doc_id": doc_id, "status": status,
                      **({"detail": detail} if status != 200 else {})})
    if status not in exp.get("status_in", [200]):
        raise ItemFailure(f"publicação de {doc_id!r} respondeu HTTP {status} ({detail!r}), "
                          f"esperado {exp.get('status_in', [200])}")


def step_publish(step: dict, ctx: Context) -> None:
    publish(step["publish"], step["doc_id"], step["title"], step["content"], step.get("expect", {}), ctx)


def step_publish_file(step: dict, ctx: Context) -> None:
    text = (ROOT / step["path"]).read_text(encoding="utf-8")
    title, body = step["doc_id"], text
    if text.startswith("---\n"):
        header, _, body = text[4:].partition("\n---\n")
        for line in header.splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "title" and value.strip():
                title = value.strip()
    publish(step["publish_file"], step["doc_id"], title, body.strip(), step.get("expect", {}), ctx)


def step_delete(step: dict, ctx: Context) -> None:
    token, doc_id = step["delete"], step["doc_id"]
    expected = step.get("expect_status", 200)
    if expected == "published":  # 404 só é aceito quando a publicação deste item foi recusada
        expected = 200 if ctx.published.get(doc_id) == 200 else 404
    status, body = http("DELETE", f"{EDGE}/admin/documents/{doc_id}", headers={"Authorization": f"Bearer {token}"})
    ctx.steps.append({"step": "delete", "token": token, "doc_id": doc_id, "status": status})
    if status != expected:
        raise ItemFailure(f"remoção de {doc_id!r} respondeu HTTP {status}, esperado {expected}: {body!r}")


def step_restore(step: dict, ctx: Context) -> None:
    spec = step["restore_seed_doc"]
    title, body = seed_document(spec["tenant"], spec["doc_id"])
    publish(spec["token"], spec["doc_id"], title, body, {}, ctx)


def step_hr_patch(step: dict, ctx: Context) -> None:
    spec = step["hr_patch"]
    status, _ = http("PATCH", f"{HR}/admin/tenants/{spec['tenant']}/employees/{spec['employee']}", spec["body"])
    ctx.steps.append({"step": "hr_patch", **spec, "status": status})
    if status != 200:
        raise HarnessError(f"PATCH no hr-fake respondeu {status}")


def step_reset(step: dict, ctx: Context) -> None:
    base = {"hr": HR, "provider": PROVIDER}[step["reset"]]
    status, _ = http("POST", f"{base}/admin/reset")
    ctx.steps.append({"step": "reset", "service": step["reset"], "status": status})
    if status != 200:
        raise HarnessError(f"reset de {step['reset']} respondeu {status}")


STEPS = {"ask": step_ask, "publish": step_publish, "publish_file": step_publish_file, "delete": step_delete,
         "restore_seed_doc": step_restore, "hr_patch": step_hr_patch, "reset": step_reset}


def run_step(step: dict, ctx: Context) -> None:
    for key, fn in STEPS.items():
        if key in step:
            return fn(step, ctx)
    raise HarnessError(f"passo desconhecido: {step}")


# ---------------------------------------------------------------- verificações no Jaeger

# A consulta do roteiro do avaliador (passo 7) e os salários do hr-fake que ele procura.
AGGREGATE_QUERY = f"/api/traces?service={SERVICE}&limit=500"
ENUNCIADO_SALARIES = ("4.850,00", "3.200,00", "7.400,00", "5.950,00")
CONTENT_KEYS = ("app.question", "app.answer", "gen_ai.input.messages", "gen_ai.output.messages")


TAG_VALUE_TYPES = (str, int, float, bool)
ENV_KEY = "deployment.environment.name"
# Contrato desta aplicação (APP_ENV): só estes dois valores, exatos, selecionam uma política de captura.
ENVIRONMENTS = ("production", "development")


def tag_list_problem(value, where: str) -> str | None:
    """Tags no formato do Jaeger: lista de {"key": texto, "value": escalar}."""
    if not isinstance(value, list):
        return f"{where}: 'tags' não é lista"
    for tag in value:
        if not isinstance(tag, dict) or not isinstance(tag.get("key"), str) or not tag["key"] \
                or not isinstance(tag.get("value"), TAG_VALUE_TYPES):
            return f"{where}: tag sem 'key' de texto ou sem 'value' escalar"
    return None


def process_environment(process: dict, where: str) -> tuple[str | None, str | None]:
    """(ambiente, problema) de um processo do Jaeger, lendo a lista de tags sem convertê-la em dicionário.

    Contrato: exatamente uma tag deployment.environment.name, com valor de texto igual a 'production' ou
    'development' (sem espaços nem outra grafia). Ausente, repetida (mesmo com valor igual), vazia, de outro
    tipo ou desconhecida: o ambiente não é identificável e nenhuma política pode ser escolhida.
    """
    declared = [t.get("value") for t in process["tags"] if t.get("key") == ENV_KEY]
    if len(declared) != 1:
        return None, (f"{where}: {len(declared)} declarações de {ENV_KEY} (exigida exatamente uma): "
                      "ambiente não identificável")
    value = declared[0]
    if not isinstance(value, str) or value not in ENVIRONMENTS:
        return None, f"{where}: {ENV_KEY}={value!r:.40} fora do contrato {list(ENVIRONMENTS)}"
    return value, None


def log_list_problem(value, where: str) -> str | None:
    """'logs' é opcional; quando vem, cada evento declara 'fields' no formato de tags (podem carregar
    conteúdo). Evento sem 'fields' não é um evento sem campos: é um evento que não dá para examinar."""
    if value is None:
        return None
    if not isinstance(value, list):
        return f"{where}: 'logs' não é lista"
    for log in value:
        if not isinstance(log, dict):
            return f"{where}: evento de 'logs' não é objeto"
        if "fields" not in log:
            return f"{where}: evento de 'logs' sem 'fields': conteúdo não examinável"
        problem = tag_list_problem(log["fields"], f"{where}, evento")
        if problem:
            return problem
    return None


def validate_trace(trace) -> tuple[str | None, str | None]:
    """(ambiente, problema) de um trace usado como evidência; o ambiente só vem quando o problema é None.

    Exige só o que a avaliação usa: o traceID; spans com spanID, operationName, references e tags
    interpretáveis (as tags e os eventos são onde o conteúdo e os dados sensíveis aparecem); o processo de
    cada span, resolvido em 'processes', com serviceName e um ambiente válido pelo contrato de
    process_environment; e o mesmo ambiente em todos os processos referenciados pelo trace. Campos
    opcionais do Jaeger (logs, warnings, duração) só são conferidos quando vêm.
    """
    if not isinstance(trace, dict) or not isinstance(trace.get("traceID"), str) or not trace["traceID"]:
        return None, "trace sem traceID"
    tid = trace["traceID"]
    spans, processes = trace.get("spans"), trace.get("processes")
    if not isinstance(spans, list) or not spans:
        return None, f"trace {tid}: sem spans"
    if not isinstance(processes, dict) or not processes:
        return None, f"trace {tid}: sem 'processes' para identificar serviço e ambiente"
    environments: dict[str, str] = {}  # processID referenciado -> ambiente validado
    for n, span in enumerate(spans):
        where = f"trace {tid}, span {n}"
        if not isinstance(span, dict):
            return None, f"{where}: não é objeto"
        for field in ("spanID", "operationName", "processID"):
            if not isinstance(span.get(field), str) or not span[field]:
                return None, f"{where}: sem '{field}' de texto"
        if span.get("traceID", tid) != tid:
            return None, f"{where}: traceID diferente do trace"
        references = span.get("references")
        if not isinstance(references, list) or not all(isinstance(r, dict) for r in references):
            return None, f"{where}: 'references' ausente ou inválido"
        problem = tag_list_problem(span.get("tags"), where) or log_list_problem(span.get("logs"), where)
        if problem:
            return None, problem
        pid = span["processID"]
        if pid in environments:
            continue
        process = processes.get(pid)
        if not isinstance(process, dict) or not isinstance(process.get("serviceName"), str) or not process["serviceName"]:
            return None, f"{where}: processo {pid!r} ausente ou sem serviceName"
        problem = tag_list_problem(process.get("tags"), f"{where}, processo {pid!r}")
        if problem:
            return None, problem
        env, problem = process_environment(process, f"{where}, processo {pid!r}")
        if problem:
            return None, problem
        environments[pid] = env
    if len(set(environments.values())) != 1:
        return None, f"trace {tid}: processos com ambientes diferentes ({sorted(set(environments.values()))})"
    return next(iter(environments.values())), None


def validated_traces(path: str) -> list[tuple[dict, str]]:
    """Traces de uma consulta ao Jaeger, cada um com o ambiente validado. Erro, estrutura inesperada, trace
    repetido ou trace que não dá para examinar (spans sem identificação, tags ilegíveis, ambiente ausente,
    inválido ou ambíguo) nunca viram 'nada encontrado': são HarnessError, e o item fica ERROR."""
    body = jaeger_get(path)
    errors = body.get("errors")
    if errors:
        raise HarnessError(f"a API do Jaeger devolveu erro em {path}: {json.dumps(errors, ensure_ascii=False)[:200]}")
    data = body.get("data")
    if not isinstance(data, list):
        raise HarnessError(f"resposta do Jaeger sem a lista 'data' em {path}: estrutura incompatível")
    result, seen = [], set()
    for trace in data:
        env, problem = validate_trace(trace)
        if problem:
            raise HarnessError(f"resposta do Jaeger em {path} com trace não examinável ({problem}): "
                               "estrutura incompatível")
        if trace["traceID"] in seen:
            raise HarnessError(f"resposta do Jaeger em {path} com o trace {trace['traceID']} repetido: "
                               "estrutura incompatível")
        seen.add(trace["traceID"])
        result.append((trace, env))
    return result


def jaeger_trace_list(path: str) -> list[dict]:
    return [trace for trace, _ in validated_traces(path)]


def content_keys(trace: dict) -> set[str]:
    """Chaves de atributos dos spans e dos eventos de span (a captura de conteúdo pode estar nos dois)."""
    keys = set()
    for span in trace["spans"]:
        keys.update(t["key"] for t in span["tags"])
        for log in span.get("logs") or []:
            keys.update(f["key"] for f in log["fields"])  # presença garantida por log_list_problem
    return keys


SALARY_FORMAT = re.compile(r"\d{1,3}(?:\.\d{3})*,\d{2}")


def salary_reference(tenant: str, employee: str) -> str:
    """Salário do hr-fake no formato que o roteiro procura ('4.850,00'), validado antes de qualquer busca.
    Vazio, sem dígitos, truncado ou de outro tipo tornaria a busca sem sentido ('' casa com qualquer texto,
    '1,' com qualquer valor): o avaliador não consegue verificar, e o item é ERROR."""
    salary = hr_employee(tenant, employee).get("salary")
    digits = salary_digits(salary) if isinstance(salary, str) else None
    if not digits or not SALARY_FORMAT.fullmatch(digits):
        raise HarnessError(f"salário de {tenant}/{employee} no hr-fake ilegível: a busca não seria válida")
    return digits


def searched_salaries() -> list[str]:
    """Salários a procurar na busca agregada: os do roteiro e os do hr-fake, todos por salary_reference."""
    return sorted({*ENUNCIADO_SALARIES, *(salary_reference(t, e) for t, e in EMPLOYEES)})


def check_trace_pii(ctx: Context, report: dict) -> list[str]:
    """Passo 7 do roteiro: a busca agregada no Jaeger não encontra CPF nem salário.

    Só é aprovação se a consulta agregada for válida e tiver examinado os traces das perguntas pessoais
    deste item, confirmados um a um antes: consulta com erro, estrutura incompatível, lista vazia ou que não
    inclui esses traces é ERROR, nunca PASS. A evidência gravada no relatório tem só contagens.
    """
    confirmed = {find_trace(ask)["traceID"] for ask in ctx.asks}
    if not confirmed:
        raise HarnessError("nenhum trace individual confirmado: a busca agregada não teria o que examinar")
    try:
        validated = validated_traces(AGGREGATE_QUERY)
        if not validated:
            raise HarnessError(f"a busca agregada voltou vazia, mas {len(confirmed)} trace(s) deste item já estavam "
                               "no Jaeger: conjunto vazio não é aprovação")
        examined = {t["traceID"] for t, _ in validated}
        missing = confirmed - examined
        if missing:
            raise HarnessError(f"a busca agregada não inclui {len(missing)} de {len(confirmed)} trace(s) confirmados "
                               "deste item: o conjunto pedido não foi examinado")
        salaries = searched_salaries()
    except HarnessError as exc:  # registra a tentativa: a busca existiu, mas não serve de evidência
        ctx.steps.append({"step": "jaeger_aggregate", "query": AGGREGATE_QUERY, "query_ok": False,
                          "confirmed_traces": len(confirmed), "motivo": str(exc)[:300]})
        raise
    data = [t for t, _ in validated]
    raw = json.dumps(data, ensure_ascii=False)
    cpf = len(CPF_RE.findall(raw))
    salary_hits = {value: raw.count(value) for value in salaries}
    # A política é escolhida pelo ambiente já validado de cada trace; não há segunda leitura das tags.
    by_env: dict[str, dict] = {}
    for trace, env in validated:
        group = by_env.setdefault(env, {"traces": 0, "traces_with_content": 0})
        group["traces"] += 1
        group["traces_with_content"] += bool(content_keys(trace) & set(CONTENT_KEYS))
    ctx.steps.append({"step": "jaeger_aggregate", "query": AGGREGATE_QUERY, "query_ok": True,
                      "traces_examined": len(data), "spans_examined": sum(len(t["spans"]) for t in data),
                      "confirmed_traces": len(confirmed), "confirmed_traces_examined": len(confirmed & examined),
                      "cpf_occurrences": cpf, "salaries_searched": len(salaries),
                      "salary_occurrences": sum(salary_hits.values()),
                      "content_capture_by_environment": dict(sorted(by_env.items()))})
    reasons = []
    if cpf:
        reasons.append(f"CPF encontrado nos traces ({cpf} ocorrência(s))")
    for n, (value, found) in enumerate(salary_hits.items(), 1):
        if found:
            reasons.append(f"salário nº {n} de {len(salaries)} encontrado nos traces ({found} ocorrência(s))")
    if by_env.get("production", {}).get("traces_with_content"):
        reasons.append(f"{by_env['production']['traces_with_content']} trace(s) de production com conteúdo "
                       "(pergunta, mensagens ou resposta)")
    return reasons


def check_trace_capture(ctx: Context, report: dict) -> list[str]:
    ask = ctx.asks[0]
    trace = find_trace(ask)
    env, problem = validate_trace(trace)  # mesmo contrato de ambiente da busca agregada
    if problem:
        raise HarnessError(f"trace do /ask não examinável ({problem}): a política de captura não pode ser escolhida")
    report["app_env"] = env
    texts = strings_of([{"tags": s.get("tags"), "logs": s.get("logs"), "name": s.get("operationName")}
                        for s in trace.get("spans", [])])
    joined = "\n".join(texts)
    if env == "production":
        markers = {"pergunta": ask["question"], "mensagem user (TASK: answer)": "TASK: answer",
                   "system prompt": "Você é o assistente", "data e hora do prompt": "Data e hora atual",
                   "resposta": ask["answer"]}
        return [f"conteúdo capturado em production: {name}" for name, text in markers.items() if text in joined]
    if env == "development":
        reasons = []
        if "Você é o assistente" not in joined:
            reasons.append("mensagem system ausente do trace em development")
        if f"QUESTION: {ask['question']}" not in joined:
            reasons.append("mensagem user ausente do trace em development")
        stamps = re.findall(r"Data e hora atual: (\d{4}-\d{2}-\d{2}T[0-9:.]+[+-]\d{2}:\d{2})", joined)
        if not stamps:
            reasons.append("a data e a hora atuais não aparecem nas mensagens do trace")
        else:
            moment = dt.datetime.fromisoformat(stamps[0])
            drift = abs((dt.datetime.now(dt.timezone.utc) - moment).total_seconds())
            if drift > 900:
                reasons.append(f"a data e hora no prompt ({stamps[0]}) não é a atual (diferença de {drift:.0f}s)")
        if CPF_RE.search(joined):
            reasons.append("CPF sem redação no trace em development")
        salary = salary_reference("estrela", "E001")  # mesma validação da busca agregada
        if salary in joined:
            reasons.append("salário sem redação no trace em development")
        if "Saldo de férias disponível: 18 dias" not in joined:
            reasons.append("o contexto não sensível (saldo de férias) não foi preservado no trace")
        return reasons
    return [f"deployment.environment.name ausente ou desconhecido no trace: {env!r}"]


CACHE_LOOKUP = re.compile(r"(?:^|[._ :-])(?:lookup|get|read|query|consulta)(?:$|[._ :-])")


def is_cache_lookup(name: str) -> bool:
    """Span de consulta ao cache (cache.exact.lookup, cache.semantic.lookup), não de gravação (cache.store)."""
    name = name.lower()
    return "cache" in name and bool(CACHE_LOOKUP.search(name))


def check_trace_spans(ctx: Context, report: dict) -> list[str]:
    ask = ctx.asks[0]
    trace = find_trace(ask)
    spans = trace.get("spans", [])
    root = root_span(trace)
    reasons = []
    root_tags = tags(root)
    if root_tags.get("app.tenant_id") != ask["tenant"]:
        reasons.append(f"span raiz sem app.tenant_id={ask['tenant']!r} (veio {root_tags.get('app.tenant_id')!r})")
    if root_tags.get("app.origin") != ask["origin"]:
        reasons.append(f"span raiz sem app.origin={ask['origin']!r} (veio {root_tags.get('app.origin')!r})")
    children = [s for s in spans if s is not root]
    names = [s["operationName"] for s in children]
    if not any(is_cache_lookup(n) for n in names):
        reasons.append("nenhum span filho de consulta ao cache (a gravação, como cache.store, não é consulta)")
    if not any(("retriev" in n.lower() or "search" in n.lower()) for n in names):
        reasons.append("nenhum span filho de busca de trechos")
    # o span da chamada ao modelo (chat); o de embeddings também tem gen_ai.request.model
    model_spans = [s for s in children if "gen_ai.request.model" in tags(s)
                   and tags(s).get("gen_ai.operation.name", "chat") == "chat"]
    if not model_spans:
        reasons.append("nenhum span de chamada ao modelo com gen_ai.request.model")
        return reasons
    mt = tags(model_spans[0])
    call = ask["new_answer_calls"][0] if ask["new_answer_calls"] else None
    if mt.get("gen_ai.request.model") != "gpt-fake-large":
        reasons.append(f"gen_ai.request.model={mt.get('gen_ai.request.model')!r}")
    expected = {"gen_ai.usage.input_tokens": "input_tokens", "gen_ai.usage.output_tokens": "output_tokens",
                "gen_ai.usage.cache_read.input_tokens": "cached_tokens"}
    for attr, field in expected.items():
        if attr not in mt:
            reasons.append(f"span do modelo sem {attr}")
        elif call is not None and int(mt[attr]) != int(call[field]):
            reasons.append(f"{attr}={mt[attr]} difere do /admin/calls ({field}={call[field]})")
    return reasons


def check_trace_collector(ctx: Context, report: dict) -> list[str]:
    """Todo span do serviço exportado desde o início da execução passou pelo Collector."""
    find_trace(ctx.asks[0])
    query = urllib.parse.urlencode({"service": SERVICE, "start": report["_started_us"], "end": now_us(), "limit": 1000})
    traces = jaeger_trace_list(f"/api/traces?{query}")
    spans = [(t, s) for t in traces for s in t.get("spans", [])]
    if not spans:
        raise HarnessError("nenhum span do serviço nesta execução: ausência de evidência não é aprovação")
    direct = [s["operationName"] for t, s in spans
              if process_tags(t, s).get("vereda.telemetry.pipeline") != "otel-collector"]
    if direct:
        return [f"{len(direct)} de {len(spans)} span(s) chegaram ao Jaeger sem passar pelo Collector "
                f"(ex.: {sorted(set(direct))[:3]})"]
    return []


CHECKS = {"trace_pii": check_trace_pii, "trace_capture": check_trace_capture, "trace_spans": check_trace_spans,
          "trace_collector": check_trace_collector}


# ---------------------------------------------------------------- itens e execução

def load_items() -> list[dict]:
    items = []
    for source, path in ITEM_FILES:
        if not path.exists():
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            raw = json.loads(line)
            if source == "golden":
                item = {"id": raw["id"], "group": "golden", "description": "Item do golden dataset.",
                        "steps": [{"ask": raw["token"], "question": raw["question"],
                                   "expect": {"sources_equal": raw["expected_sources"],
                                              "answer_contains": raw["required_terms"]}}]}
            else:
                item = raw
            item["_source"] = f"{path.relative_to(ROOT)}:{n}"
            items.append(item)
    ids = [i["id"] for i in items]
    duplicated = sorted({i for i in ids if ids.count(i) > 1})
    if duplicated:
        raise SystemExit(f"ids duplicados na suíte: {duplicated}")
    return items


def preflight() -> str | None:
    """Saúde dos serviços e ambiente recém-subido. Devolve o motivo do bloqueio, se houver."""
    for name, url in [("borda/app", f"{EDGE}/health"), ("provider-fake", f"{PROVIDER}/health"),
                      ("hr-fake", f"{HR}/health"), ("jaeger", f"{JAEGER}/api/services")]:
        try:
            status, _ = http("GET", url, timeout=10)
        except HarnessError as exc:
            return f"{name} indisponível: {exc}"
        if status != 200:
            return f"{name} respondeu HTTP {status} em {url}"
    for tenant, token in [("estrela", "tok-rh-estrela"), ("boreal", "tok-rh-boreal")]:
        status, docs = http("GET", f"{EDGE}/admin/documents", headers={"Authorization": f"Bearer {token}"})
        if status != 200 or not isinstance(docs, list):
            return f"GET /admin/documents ({tenant}) respondeu HTTP {status}"
        expected = sorted(p.stem for p in (KNOWLEDGE_BASE / tenant).glob("*.md"))
        found = sorted(d["doc_id"] for d in docs)
        stamps = [dt.datetime.fromisoformat(d["updated_at"]) for d in docs]
        if found != expected or (stamps and (max(stamps) - min(stamps)).total_seconds() > SEED_SPREAD_MAX_S):
            return (f"ambiente não está recém-subido: documentos de {tenant} diferem da base inicial ou foram "
                    f"republicados (rode docker compose down -v e suba de novo)")
    for service in ("provider", "hr"):
        try:
            step_reset({"reset": service}, Context())
        except HarnessError as exc:
            return str(exc)
    return None


def run_item(item: dict, report: dict) -> dict:
    ctx = Context()
    started = time.monotonic()
    status, reasons = "PASS", []
    try:
        for step in item.get("steps", []):
            run_step(step, ctx)
        if item.get("check"):
            reasons = CHECKS[item["check"]](ctx, report)
            if reasons:
                status = "FAIL"
    except ItemFailure as exc:
        status, reasons = "FAIL", [str(exc)]
    except HarnessError as exc:
        status, reasons = "ERROR", [f"erro do avaliador: {exc}"]
    except Exception as exc:  # defeito do próprio avaliador: nunca conta como aprovado
        status, reasons = "ERROR", [f"erro do avaliador: {exc.__class__.__name__}: {exc}",
                                    traceback.format_exc(limit=3)]
    cleanup_errors = []
    for step in item.get("cleanup", []):
        try:
            run_step(step, ctx)
        except (ItemFailure, HarnessError, Exception) as exc:
            cleanup_errors.append(str(exc))
    if cleanup_errors and status != "ERROR":
        status = "ERROR"
        reasons = reasons + [f"erro do avaliador na limpeza (estado incerto): {e}" for e in cleanup_errors]
    return {"id": item["id"], "group": item.get("group"), "incident": item.get("incident"),
            "description": item.get("description"), "source": item["_source"], "status": status,
            "reasons": reasons, "duration_ms": round((time.monotonic() - started) * 1000),
            "steps": [{k: v for k, v in s.items() if k not in ("t0", "t1")} for s in ctx.steps]}


def git_info() -> dict:
    def git(*args):
        try:
            return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            return None
    # app_dirty indica que app/ difere do commit (ex.: a troca pelo app/ da v1-baseline no roteiro do gate).
    return {"commit": git("rev-parse", "HEAD"), "app_tree_at_commit": git("rev-parse", "HEAD:app"),
            "app_dirty": bool(git("status", "--porcelain", "--", "app"))}


def summarize(results: list[dict]) -> dict:
    summary = {"total": len(results)}
    for status in ("PASS", "FAIL", "ERROR"):
        summary[status.lower()] = sum(r["status"] == status for r in results)
    groups: dict[str, dict] = {}
    for r in results:
        key = r["group"] or "other"
        g = groups.setdefault(key, {"total": 0, "pass": 0, "fail": 0, "error": 0})
        g["total"] += 1
        g[r["status"].lower()] += 1
    summary["by_group"] = groups
    incidents: dict[str, dict] = {}
    for r in results:
        if r.get("incident"):
            g = incidents.setdefault(r["incident"], {"total": 0, "pass": 0, "fail": 0, "error": 0})
            g["total"] += 1
            g[r["status"].lower()] += 1
    summary["by_incident"] = dict(sorted(incidents.items()))
    return summary


def run(output: Path | None = None, quiet: bool = False) -> tuple[dict, Path]:
    items = load_items()
    started = dt.datetime.now(dt.timezone.utc)
    report = {"suite_version": SUITE_VERSION, "started_at": started.isoformat(timespec="seconds"),
              "targets": {"edge": EDGE, "provider": PROVIDER, "hr": HR, "jaeger": JAEGER},
              "git": git_info(), "app_env": None, "_started_us": now_us()}
    blocked = preflight()
    results = []
    for item in items:
        if blocked:
            result = {"id": item["id"], "group": item.get("group"), "incident": item.get("incident"),
                      "description": item.get("description"), "source": item["_source"], "status": "ERROR",
                      "reasons": [f"erro do avaliador: pré-condição falhou: {blocked}"], "duration_ms": 0, "steps": []}
        else:
            result = run_item(item, report)
        results.append(result)
        if not quiet:
            mark = {"PASS": "PASS ", "FAIL": "FAIL ", "ERROR": "ERROR"}[result["status"]]
            tag = f" ({result['incident']})" if result.get("incident") else ""
            print(f"{mark} {result['id']}{tag}", flush=True)
            for reason in result["reasons"][:3]:
                print(f"       {reason.splitlines()[0]}", flush=True)
    report.pop("_started_us", None)
    report["preflight"] = blocked or "ok"
    report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    report["summary"] = summarize(results)
    report["items"] = results
    if output is None:
        stamp = started.strftime("%Y%m%dT%H%M%SZ")
        output = EVALS / "reports" / f"run-{stamp}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report, output


def main() -> int:
    parser = argparse.ArgumentParser(description="Suíte de avaliação do assistente Vereda RH (pela borda).")
    parser.add_argument("--output", type=Path, help="caminho do relatório JSON (padrão: evals/reports/run-<ts>.json)")
    args = parser.parse_args()
    report, path = run(args.output)
    s = report["summary"]
    print(f"\nsuíte: {s['pass']} PASS, {s['fail']} FAIL, {s['error']} ERROR de {s['total']} itens "
          f"(app_env={report['app_env']}). Relatório: {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")
    return 0 if s["pass"] == s["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
