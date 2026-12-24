"""Where the time and the tokens go: OpenTelemetry traces of searches and model calls.

Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set (docker compose --profile trace up -d starts a
local Jaeger to read them). Spans hold durations, model names, token counts and scores, never
the request, the CV or an answer.
"""

from __future__ import annotations

import os

from opentelemetry import propagate, trace

tracer = trace.get_tracer("job_radar")


def setup(service: str) -> None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)


def trace_headers() -> dict[str, str]:
    """Sent with a request, so that the app's spans join the caller's trace."""
    headers: dict[str, str] = {}
    propagate.inject(headers)
    return headers


def model_call(model: str, provider: str):
    """A span named and filled as OpenTelemetry's conventions for generative AI ask."""
    return tracer.start_as_current_span(
        f"chat {model}",
        kind=trace.SpanKind.CLIENT,
        attributes={
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
        },
    )


def tokens(span: trace.Span, read: int | None, written: int | None) -> None:
    if read is not None:
        span.set_attribute("gen_ai.usage.input_tokens", read)
    if written is not None:
        span.set_attribute("gen_ai.usage.output_tokens", written)
