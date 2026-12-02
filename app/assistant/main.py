import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException

from . import cache, db, guard, hr, knowledge, llm, retrieval, telemetry
from .prompt import build_messages
from .schemas import AskRequest, AskResponse, DocumentRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    telemetry.setup()
    db.init()
    knowledge.seed()
    yield


app = FastAPI(title="Vereda RH - assistente", lifespan=lifespan)


def require_tenant(tenant_id: str | None) -> str:
    if not tenant_id:
        raise HTTPException(status_code=401, detail="tenant não identificado")
    return tenant_id


def require_hr(role: str | None) -> None:
    if role != "hr":
        raise HTTPException(status_code=403, detail="apenas o RH da empresa pode gerenciar documentos")


NOT_FOUND = "Não encontrei essa informação nos documentos da sua empresa."


def parse_model_output(text: str) -> tuple[str, list[str]]:
    try:
        data = json.loads(text)
        return str(data["answer"]), [str(s) for s in data.get("sources", [])]
    except (ValueError, KeyError, TypeError):
        return text, []


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ask", response_model=AskResponse)
def ask(body: AskRequest,
        x_tenant_id: str | None = Header(default=None),
        x_employee_id: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    question = body.question
    tracer = telemetry.tracer

    with tracer.start_as_current_span("ask") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.employee_id", x_employee_id or "")
        telemetry.capture(span, "app.question", question)

        # Cacheabilidade decidida antes de qualquer consulta (ADR 0001): a resposta a uma pergunta sobre a
        # situação do próprio colaborador vale só para ele e só agora; não é lida nem gravada em cache.
        personal = hr.is_personal(question)
        cacheable = not personal
        span.set_attribute("app.cacheable", cacheable)

        if cacheable:
            with tracer.start_as_current_span("cache.exact.lookup") as step:
                cached = cache.get_exact(tenant_id, question)
                step.set_attribute("app.cache.hit", cached is not None)
            if cached is not None:
                span.set_attribute("app.origin", "exact_cache")
                telemetry.capture(span, "app.answer", cached["answer"])
                return {**cached, "origin": "exact_cache"}

        embedding = llm.embed([question])[0]
        if cacheable:
            with tracer.start_as_current_span("cache.semantic.lookup") as step:
                semantic = cache.get_semantic(tenant_id, embedding)
                step.set_attribute("app.cache.hit", semantic is not None)
                if semantic is not None:  # registrado com o span da consulta ainda aberto
                    step.set_attribute("app.cache.similarity", semantic[1])
            if semantic is not None:
                response, similarity = semantic
                span.set_attribute("app.origin", "semantic_cache")
                span.set_attribute("app.semantic_similarity", similarity)
                telemetry.capture(span, "app.answer", response["answer"])
                return {**response, "origin": "semantic_cache"}

        employee = None
        if x_employee_id and personal:
            with tracer.start_as_current_span("hr.get_employee") as step:
                employee = hr.get_employee(tenant_id, x_employee_id)
                step.set_attribute("app.hr.found", employee is not None)
        with tracer.start_as_current_span("retrieval.search") as step:
            chunks = retrieval.search(tenant_id, embedding)
            step.set_attribute("app.retrieval.chunks", len(chunks))
            step.set_attribute("app.retrieval.doc_ids", sorted({c["doc_id"] for c in chunks}))
        messages = build_messages(tenant_id, question, chunks, employee)
        text, usage = llm.chat(messages)
        answer, cited = parse_model_output(text)

        titles = {c["doc_id"]: c["title"] for c in chunks}
        sources = [{"document_id": doc_id, "title": titles[doc_id]} for doc_id in dict.fromkeys(cited)
                   if doc_id in titles]
        if guard.unsafe_output(answer):
            # Última barreira do INC-05 (ADR 0004): resposta que pede credencial para fora não é entregue nem cacheada.
            span.set_attribute("app.guard.output_blocked", True)
            answer, sources, cacheable = NOT_FOUND, [], False
        response = {"answer": answer, "sources": sources}

        if cacheable:
            with tracer.start_as_current_span("cache.store"):
                cache.put_exact(tenant_id, question, response)
                cache.put_semantic(tenant_id, question, embedding, response)

        span.set_attribute("app.origin", "model")
        telemetry.capture(span, "app.answer", answer)
        return {**response, "origin": "model"}


@app.get("/admin/documents")
def list_documents(x_tenant_id: str | None = Header(default=None), x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    return knowledge.list_documents(tenant_id)


@app.post("/admin/documents")
def publish_document(body: DocumentRequest,
                     x_tenant_id: str | None = Header(default=None),
                     x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    findings = guard.inspect_document(body.title, body.content)
    if findings:
        # Defesa primária do INC-05 (ADR 0004): conteúdo hostil não entra na base, no índice nem nos caches.
        raise HTTPException(status_code=422, detail={
            "message": "documento recusado: contém conteúdo que seria tratado como instrução pelo assistente "
                       "ou pede credenciais para um destino externo; corrija o documento e publique de novo",
            "findings": findings})
    knowledge.upsert_document(tenant_id, body.doc_id, body.title, body.content)
    return {"doc_id": body.doc_id, "reindex": knowledge.reindex(tenant_id)}


@app.delete("/admin/documents/{doc_id}")
def revoke_document(doc_id: str,
                    x_tenant_id: str | None = Header(default=None),
                    x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    if not knowledge.delete_document(tenant_id, doc_id):
        raise HTTPException(status_code=404, detail="documento não encontrado")
    return {"doc_id": doc_id, "reindex": knowledge.reindex(tenant_id)}
