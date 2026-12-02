#!/usr/bin/env python3
"""Evidências sanitizadas do roteiro do avaliador (passos 7 e 8), para a auditoria independente.

Só biblioteca padrão. Grava JSON em evidencia/ com contagens e identificadores, nunca CPF, salário ou
conteúdo bruto de trace. Sai com 1 quando a expectativa do passo não se cumpre.

    evidencia.py jaeger <rotulo> production|development
    evidencia.py gate <cenario> <relatorio.json> <exit> aprovado|reprovado-itens|reprovado-erro <arvore-app>
    evidencia.py sanitizar <diretorio>...
"""

import json
import re
import sys
import urllib.request
from pathlib import Path

OUT = Path("evidencia")
JAEGER = "http://localhost:16686"
QUERY = "/api/traces?service=vereda-assistant&limit=500"
# Exatamente a expressão do passo 7 do roteiro oficial.
ROTEIRO_PII = re.compile(r"[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00")
CPF = re.compile(r"[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}")
SALARIES = ("4.850,00", "3.200,00", "7.400,00", "5.950,00")
QUESTION = "Quantos dias de férias eu tenho"
CONTENT_KEYS = {"app.question", "app.answer", "gen_ai.input.messages", "gen_ai.output.messages"}
STAMP = re.compile(r"Data e hora atual: (\d{4}-\d{2}-\d{2}T[0-9:.]+[+-]\d{2}:\d{2})")
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def write(name: str, data: dict) -> None:
    OUT.mkdir(exist_ok=True)
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False, indent=2))


def tags(span: dict) -> dict:
    return {t["key"]: t["value"] for t in span.get("tags") or []}


def env_of(trace: dict, span: dict) -> str | None:
    process = (trace.get("processes") or {}).get(span.get("processID"), {})
    return {t["key"]: t["value"] for t in process.get("tags") or []}.get("deployment.environment.name")


def strings(value) -> list[str]:
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in [str(k), *strings(v)]]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return [] if value is None else [str(value)]


def jaeger(label: str, expected: str) -> int:
    with _opener.open(JAEGER + QUERY, timeout=30) as response:
        status, raw = response.status, response.read().decode("utf-8")
    problems = []
    body = json.loads(raw)
    data = body.get("data") if isinstance(body, dict) else None
    valid = status == 200 and isinstance(data, list) and not body.get("errors") and all(
        isinstance(t, dict) and t.get("traceID") and t.get("spans") for t in data)
    if not valid:
        problems.append("consulta inválida: HTTP, 'errors' ou estrutura incompatível")
        data = data if isinstance(data, list) else []
    if not data:
        problems.append("consulta sem traces: conjunto vazio não é prova")
    text = raw + "\n" + "\n".join(strings(data))  # cru (como o curl do roteiro) e decodificado
    by_env: dict[str, dict] = {}
    model_trace = None
    for trace in data:
        root = next((s for s in trace["spans"] if not any(r.get("refType") == "CHILD_OF"
                                                          for r in s.get("references") or [])), trace["spans"][0])
        env = by_env.setdefault(str(env_of(trace, root)), {"traces": 0, "traces_with_content": 0,
                                                           "traces_with_messages_and_datetime": 0})
        env["traces"] += 1
        keys = {k for s in trace["spans"] for k in tags(s)}
        env["traces_with_content"] += bool(keys & CONTENT_KEYS)
        messages = [str(tags(s).get("gen_ai.input.messages", "")) for s in trace["spans"]]
        env["traces_with_messages_and_datetime"] += any(STAMP.search(m) for m in messages)
        env.setdefault("ocorrencias_pergunta_do_passo_3", 0)
        env["ocorrencias_pergunta_do_passo_3"] += "\n".join(strings(trace)).count(QUESTION)
        names = {s["operationName"] for s in trace["spans"]}
        if (tags(root).get("app.origin") == "model" and "chat gpt-fake-large" in names
                and env_of(trace, root) == expected and model_trace is None):
            model_trace = (trace, root)
    evidence = {
        "passo": 7, "rotulo": label, "ambiente_esperado": expected, "consulta": QUERY, "http_status": status,
        "consulta_valida": valid, "traces_examinados": len(data),
        "spans_examinados": sum(len(t.get("spans") or []) for t in data),
        "grep_do_roteiro_cpf_e_salarios": len(ROTEIRO_PII.findall(raw)),
        "ocorrencias_cpf": len(CPF.findall(text)),
        "ocorrencias_salarios_do_enunciado": sum(text.count(s) for s in SALARIES),
        "grep_do_roteiro_pergunta_do_passo_3": raw.count(QUESTION),
        "ocorrencias_pergunta_do_passo_3_decodificada": "\n".join(strings(data)).count(QUESTION),
        "marcas_de_redacao": {"[CPF REDIGIDO]": text.count("[CPF REDIGIDO]"),
                              "[SALÁRIO REDIGIDO]": text.count("[SALÁRIO REDIGIDO]")},
        "captura_por_ambiente": dict(sorted(by_env.items())),
    }
    if model_trace:
        trace, root = model_trace
        chat = next(s for s in trace["spans"] if s["operationName"] == "chat gpt-fake-large")
        ct = tags(chat)
        stamps = STAMP.findall(str(ct.get("gen_ai.input.messages", "")))
        evidence["trace_de_pergunta_respondida_pelo_modelo"] = {
            "traceID": trace["traceID"], "spans": sorted(s["operationName"] for s in trace["spans"]),
            "raiz": {k: v for k, v in tags(root).items() if k in ("app.tenant_id", "app.origin", "app.cacheable")},
            "raiz_tem_conteudo": bool(set(tags(root)) & CONTENT_KEYS),
            "chat_gen_ai": {k: v for k, v in ct.items() if k.startswith("gen_ai.") and k not in CONTENT_KEYS},
            "chat_tem_mensagens": "gen_ai.input.messages" in ct,
            "data_e_hora_nas_mensagens": stamps[:1],
        }
    else:
        problems.append(f"nenhum trace de pergunta respondida pelo modelo em {expected}")
    if evidence["grep_do_roteiro_cpf_e_salarios"] or evidence["ocorrencias_cpf"] or evidence["ocorrencias_salarios_do_enunciado"]:
        problems.append("CPF ou salário encontrado no Jaeger")
    if by_env.get("production", {}).get("traces_with_content"):
        problems.append("trace de production com conteúdo")
    if by_env.get("production", {}).get("ocorrencias_pergunta_do_passo_3"):
        problems.append("a pergunta do passo 3 aparece em traces de production")
    # O grep cru do roteiro vale enquanto o Jaeger só tem production; depois da troca, os traces de
    # development (que podem ter a pergunta) ficam no mesmo Jaeger, e a conta passa a ser por ambiente.
    if expected == "production" and "development" not in by_env and evidence["grep_do_roteiro_pergunta_do_passo_3"]:
        problems.append("a pergunta do passo 3 aparece nos traces em production")
    if expected == "development":
        if not by_env.get("development", {}).get("traces_with_messages_and_datetime"):
            problems.append("nenhum trace de development com as mensagens e a data e hora")
        if not (model_trace and evidence["trace_de_pergunta_respondida_pelo_modelo"]["data_e_hora_nas_mensagens"]):
            problems.append("o trace do modelo em development não mostra a data e hora nas mensagens")
    evidence["problemas"] = problems
    evidence["resultado"] = "OK" if not problems else "FALHOU"
    write(f"passo7-{label}.json", evidence)
    return 0 if not problems else 1


def gate(scenario: str, report_path: str, exit_code: str, expected: str, app_tree: str) -> int:
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    items = report.get("items") or []
    s = report.get("summary", {})
    g = report.get("gate", {})
    rows = [{"id": i["id"], "incident": i.get("incident"), "status": i["status"],
             "motivo": (i.get("reasons") or [""])[0].splitlines()[0][:300] if i["status"] != "PASS" else ""}
            for i in items]
    evidence = {"passo": 8, "cenario": scenario, "exit_code": int(exit_code), "arvore_app_usada": app_tree,
                "git": report.get("git"), "app_env": report.get("app_env"), "preflight": report.get("preflight"),
                "contagem": {k: s.get(k) for k in ("total", "pass", "fail", "error")},
                "gate": g.get("summary"), "itens_reprovados_no_gate": [
                    {k: f[k] for k in ("id", "incident", "baseline", "current")} | {"motivo": f["reasons"][0][:300]}
                    for f in g.get("failures", [])],
                "itens": rows}
    problems = []
    if expected == "aprovado" and (int(exit_code) != 0 or s.get("pass") != s.get("total")):
        problems.append("esperado gate aprovado com todos os itens PASS")
    if expected == "reprovado-itens":
        if int(exit_code) != 1:
            problems.append("esperado exit 1")
        if s.get("error") or report.get("preflight") != "ok":
            problems.append("a reprovação precisa vir dos itens avaliados, sem ERROR de preparação")
        if not s.get("fail"):
            problems.append("nenhum item em FAIL")
    if expected == "reprovado-erro" and (int(exit_code) != 1 or s.get("error") != s.get("total")):
        problems.append("esperado exit 1 com todos os itens em ERROR")
    evidence["problemas"] = problems
    evidence["resultado"] = "OK" if not problems else "FALHOU"
    write(f"passo8-{scenario}.json", evidence)
    return 0 if not problems else 1


def sanitize(*dirs: str) -> int:
    found = []
    for d in dirs:
        for path in sorted(Path(d).rglob("*")):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                hits = len(CPF.findall(text)) + sum(text.count(v) for v in SALARIES)
                if hits:
                    found.append(f"{path}: {hits}")
    print("sanitização:", "nenhum CPF nem salário nos arquivos publicados" if not found else found)
    return 1 if found else 0


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    sys.exit({"jaeger": jaeger, "gate": gate, "sanitizar": sanitize}[command](*args))
