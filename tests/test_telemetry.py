"""Traces: what they measure, and what they must never contain."""

import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from job_radar import llm, telemetry


def test_a_model_call_is_traced_without_its_text(monkeypatch):
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))
    reply = {"message": {"content": "answer"}, "prompt_eval_count": 120, "eval_count": 8}
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=reply)))
    llm.ollama_chat("qwen", [{"role": "user", "content": "my CV"}], http, 2048, "0")
    (span,) = spans.get_finished_spans()
    assert span.name == "chat qwen"
    assert span.attributes["gen_ai.usage.input_tokens"] == 120
    assert span.attributes["gen_ai.usage.output_tokens"] == 8
    assert "my CV" not in span.to_json() and "answer" not in span.to_json()
