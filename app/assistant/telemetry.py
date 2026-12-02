"""Traces da aplicação, exportados por OTLP/HTTP para o OpenTelemetry Collector (ADR 0005).

Política de captura de conteúdo, decidida só por APP_ENV:
- development: as mensagens enviadas ao modelo (system e user), a resposta e a pergunta vão para o trace,
  para o suporte investigar. CPF e salário são redigidos no Collector antes de chegar ao Jaeger.
- qualquer outro valor (production é o padrão): nenhum conteúdo vai para o trace.
"""

import json

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from . import config

CAPTURE_CONTENT = config.APP_ENV == "development"


def setup() -> None:
    resource = Resource.create({"service.name": config.OTEL_SERVICE_NAME,
                                "deployment.environment.name": config.APP_ENV})
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=f"{config.OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    trace.set_tracer_provider(provider)


tracer = trace.get_tracer("assistant")


def capture(span, key: str, value) -> None:
    """Grava conteúdo no span somente em development."""
    if CAPTURE_CONTENT:
        span.set_attribute(key, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def capture_messages(span, messages: list[dict]) -> None:
    """gen_ai.input.messages no formato das GenAI semantic conventions, somente em development."""
    capture(span, "gen_ai.input.messages",
            [{"role": m["role"], "parts": [{"type": "text", "content": m["content"]}]} for m in messages])
