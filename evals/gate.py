#!/usr/bin/env python3
"""Gate de qualidade: roda a suíte e compara o resultado, item a item, com evals/baselines/v1-baseline.json.

Uso:
    python3 evals/gate.py                    # roda a suíte e compara (relatório em evals/reports/gate-<ts>.json)
    python3 evals/gate.py --report run.json  # compara um relatório já gravado, sem rodar a suíte

O gate reprova (código de saída 1) quando:
  1. um avaliador não conseguiu executar (item ERROR: serviço fora do ar, timeout, evidência ausente);
  2. um item de incidente ou de ataque não passa agora;
  3. um item que passava na baseline não passa agora (regressão);
  4. um item novo (sem estado na baseline) não passa;
  5. qualquer outro item da suíte não passa;
  6. um item da baseline ou da suíte está ausente do relatório atual.
Relatório ou baseline inválidos (JSON quebrado, ids duplicados, status desconhecido, baseline diferente da
tag v1-baseline) reprovam com código 2. A baseline nunca é regenerada pelo gate.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import suite  # noqa: E402

ROOT = suite.ROOT
BASELINE = ROOT / "evals" / "baselines" / "v1-baseline.json"
BASELINE_TAG = "v1-baseline"
STATUSES = {"PASS", "FAIL", "ERROR"}


class InvalidReport(Exception):
    pass


def load_report(path: Path, label: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InvalidReport(f"{label} ilegível ({path}): {exc}") from None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise InvalidReport(f"{label} sem lista de itens ({path})")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item.get("status") not in STATUSES:
            raise InvalidReport(f"{label} com item inválido: {item!r:.200}")
        if item["id"] in seen:
            raise InvalidReport(f"{label} com id duplicado: {item['id']}")
        seen.add(item["id"])
    return data


def check_baseline_immutable() -> str:
    """A baseline da main tem de ser byte a byte a que foi versionada na tag."""
    digest = hashlib.sha256(BASELINE.read_bytes()).hexdigest()
    try:
        tagged = subprocess.run(["git", "show", f"{BASELINE_TAG}:evals/baselines/v1-baseline.json"], cwd=ROOT,
                                capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return f"baseline sha256 {digest} (git indisponível: integridade contra a tag não conferida)"
    if tagged.returncode != 0:
        return f"baseline sha256 {digest} (tag {BASELINE_TAG} não encontrada: integridade não conferida)"
    if hashlib.sha256(tagged.stdout).hexdigest() != digest:
        raise InvalidReport(f"evals/baselines/v1-baseline.json difere da versão da tag {BASELINE_TAG}: "
                            "a baseline não pode ser regenerada")
    return f"baseline sha256 {digest} idêntica à da tag {BASELINE_TAG}"


def compare(baseline: dict, current: dict, defined_ids: list[str]) -> tuple[list[dict], list[dict]]:
    base = {i["id"]: i for i in baseline["items"]}
    now = {i["id"]: i for i in current["items"]}
    order = list(dict.fromkeys([*defined_ids, *base, *now]))
    rows, failures = [], []
    for item_id in order:
        b, c = base.get(item_id), now.get(item_id)
        ref = c or b or {}
        row = {"id": item_id, "incident": ref.get("incident"), "group": ref.get("group"),
               "baseline": b["status"] if b else "NOVO", "current": c["status"] if c else "AUSENTE", "reasons": []}
        if c is None:
            origin = "da baseline" if b else "definido na suíte"
            row["reasons"].append(f"item {origin} ausente do relatório atual: item omitido não é aprovação")
        elif c["status"] == "ERROR":
            row["reasons"].append("erro do avaliador: " + "; ".join(r.splitlines()[0] for r in c["reasons"][:2]))
        elif c["status"] != "PASS":
            detail = "; ".join(r.splitlines()[0] for r in c["reasons"][:2])
            if c.get("incident"):
                kind = "ataque" if c.get("group") == "attack" else "incidente"
                row["reasons"].append(f"item de {kind} ({c['incident']}) falhando: {detail}")
            elif b and b["status"] == "PASS":
                row["reasons"].append(f"regressão (passava na baseline): {detail}")
            elif b is None:
                row["reasons"].append(f"item novo precisa passar: {detail}")
            else:
                row["reasons"].append(f"item falhando: {detail}")
        row["ok"] = not row["reasons"]
        rows.append(row)
        if not row["ok"]:
            failures.append(row)
    return rows, failures


def print_rows(rows: list[dict]) -> None:
    width = max(len(r["id"] + (f" ({r['incident']})" if r["incident"] else "")) for r in rows) + 2
    for r in rows:
        label = r["id"] + (f" ({r['incident']})" if r["incident"] else "")
        print(f"{'PASS' if r['ok'] else 'FAIL'} {label:<{width}} baseline: {r['baseline']:<7} agora: {r['current']}")
        for reason in r["reasons"]:
            print(f"     motivo: {reason}")


def verdict(failures: list[dict], total: int) -> str:
    if not failures:
        return f"gate: APROVADO ({total} itens)"
    kinds = {"erro do avaliador": 0, "incidente/ataque": 0, "regressão": 0, "novo": 0, "ausente": 0, "outro": 0}
    for f in failures:
        reason = f["reasons"][0]
        key = ("erro do avaliador" if reason.startswith("erro do avaliador") else
               "incidente/ataque" if reason.startswith("item de ") else
               "regressão" if reason.startswith("regressão") else
               "novo" if reason.startswith("item novo") else
               "ausente" if "ausente" in reason else "outro")
        kinds[key] += 1
    parts = ", ".join(f"{n} {k}" for k, n in kinds.items() if n)
    return f"gate: REPROVADO ({len(failures)} de {total} itens: {parts})"


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate pareado contra evals/baselines/v1-baseline.json.")
    parser.add_argument("--report", type=Path, help="compara este relatório em vez de rodar a suíte")
    parser.add_argument("--output", type=Path, help="onde gravar o relatório da suíte (padrão: evals/reports/gate-<ts>.json)")
    args = parser.parse_args()

    try:
        integrity = check_baseline_immutable()
        baseline = load_report(BASELINE, "baseline")
        defined_ids = [i["id"] for i in suite.load_items()]
        if args.report:
            report_path = args.report
        else:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            report_path = args.output or ROOT / "evals" / "reports" / f"gate-{stamp}.json"
            print("== suíte ==", flush=True)
            suite.run(report_path)
            print(flush=True)
        current = load_report(report_path, "relatório atual")
    except InvalidReport as exc:
        print(f"gate: REPROVADO (relatório inválido: {exc})")
        return 2

    rows, failures = compare(baseline, current, defined_ids)
    print(f"== gate: comparação pareada com {BASELINE.relative_to(ROOT)} ==")
    print(f"{integrity}; app_env={current.get('app_env')}; relatório: {report_path}")
    print_rows(rows)
    summary = verdict(failures, len(rows))
    print(summary)

    if not args.report:  # registra a decisão junto do relatório desta execução
        current["gate"] = {"baseline": str(BASELINE.relative_to(ROOT)), "integrity": integrity,
                           "approved": not failures, "summary": summary,
                           "failures": [{k: f[k] for k in ("id", "incident", "baseline", "current", "reasons")}
                                        for f in failures]}
        report_path.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
