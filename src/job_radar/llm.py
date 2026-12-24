"""Which language model answers: Claude (API) or a local model served by Ollama.

The model name chooses: RADAR_LLM=ollama:qwen3.5:4b sends every call to Ollama on this
computer, with no key and nothing leaving it; otherwise Claude (RADAR_CLAUDE_MODEL, key in
RADAR_ANTHROPIC_API_KEY). Both answer in the same validated Pydantic structure: Ollama is
given the model's JSON schema as the required format, and its answer is validated like
Claude's. Analyses are cached per model name, so their answers never mix.
"""

from __future__ import annotations

import os

import httpx
from pydantic import BaseModel

from .telemetry import model_call, tokens

MODEL = os.environ.get("RADAR_LLM") or os.environ.get("RADAR_CLAUDE_MODEL", "claude-opus-5-5")
OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
LOCAL = "ollama:"


def is_local(model: str) -> bool:
    return model.startswith(LOCAL)


def ollama_chat(
    model: str,
    messages: list[dict],
    client: httpx.Client | None,
    num_ctx: int,
    keep_alive: str,
    **fields,
) -> dict:
    """One message from a model served by Ollama; `fields` go into the request as they are."""
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": False,  # a short structured task: reasoning tokens only add latency
        # Every layer on the graphics card: left alone, Ollama kept 14 of 33 on a 4 GB card and
        # wrote 5 tokens/s instead of 28.
        "options": {"temperature": 0, "num_ctx": num_ctx, "num_gpu": 99, "num_predict": 2048},
        "keep_alive": keep_alive,
    } | fields
    # A cold model loads from disk first: allow minutes, not seconds.
    http = client or httpx.Client(timeout=300)
    with model_call(model, "ollama") as span:
        resp = http.post(f"{OLLAMA}/api/chat", json=body)
        if resp.status_code >= 500:  # no room on the card: let Ollama share with the processor
            del body["options"]["num_gpu"]
            resp = http.post(f"{OLLAMA}/api/chat", json=body)
        resp.raise_for_status()
        answer = resp.json()
        tokens(span, answer.get("prompt_eval_count"), answer.get("eval_count"))
    return answer["message"]


def ollama_parse(
    model: str,
    output: type[BaseModel],
    system: str,
    content: str,
    client: httpx.Client | None,
    more: bool = False,
) -> BaseModel:
    """One answer from a local model, held to `output`'s JSON schema, then validated. `more`: a
    second question follows at once, so the model stays loaded for it."""
    message = ollama_chat(
        model.removeprefix(LOCAL),
        [{"role": "system", "content": system}, {"role": "user", "content": content}],
        client,
        num_ctx=6144,  # holds the CV, an offer and the answer
        # Unloaded right after answering: on a 4 GB card the re-ranker comes next and needs the
        # room (both loaded, re-ranking 50 offers took 2 min instead of 6 s). A reload from the
        # disk cache costs a few seconds.
        keep_alive=os.environ.get("RADAR_LLM_KEEP_ALIVE", "30s" if more else "0"),
        format=output.model_json_schema(),
    )
    return output.model_validate_json(message["content"])


def claude_parse(api, **request):
    """One structured answer from Claude, with its duration and its tokens traced."""
    with model_call(request["model"], "anthropic") as span:
        response = api.beta.messages.parse(**request)
        usage = getattr(response, "usage", None)
        tokens(span, getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None))
    return response
