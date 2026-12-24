"""The full retrieval pipeline: rewrite -> hybrid search -> re-rank -> schools -> confidence.

Each stage can be switched off, which is what the evaluation uses to measure what each one
brings (ablation).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

import psycopg

from .models import Kind
from .rerank import Reranker, rerank
from .rewrite import RewrittenQuery
from .search import Candidate, Mode, SearchQuery, keywords_of, search
from .telemetry import tracer

# Below this re-ranking score for the best candidate, the radar says it found nothing
# convincing instead of presenting weak matches as answers. Set on the evaluation set
# (radar eval score, 9 requests across France, November 2026): every request with relevant
# offers had a best offer scoring 0.68 or more, no relevant offer scored below 0.51, and the
# request with nothing to find (a data apprenticeship within 30 km of Mulhouse) never went
# above 0.29. 0.4 leaves a margin on both sides. (October's set, around Mulhouse with Claude
# rewriting, had put it at 0.2.) Offers below the threshold are still listed, apart.
CONFIDENCE = 0.4


@dataclass
class Results:
    query: SearchQuery
    rewritten: RewrittenQuery | None
    candidates: list[Candidate]
    confident: bool
    best_score: float | None


def demote_schools(candidates: Sequence[Candidate]) -> list[Candidate]:
    """An offer posted by a school for its own programme cannot be an answer for a student
    enrolled elsewhere, however well it reads: its score is scaled under the confidence
    threshold, so it stays visible, among the less convincing ones."""
    scaled = [
        replace(c, extra=c.extra | {"rerank": c.extra["rerank"] * CONFIDENCE}) if c.school else c
        for c in candidates
    ]
    return sorted(scaled, key=lambda c: -c.extra["rerank"])


def find(
    conn: psycopg.Connection,
    request: str,
    latitude: float,
    longitude: float,
    radius_km: float,
    embedder,
    kinds: Sequence[Kind] = (),
    profile: str = "",
    rewriter: Callable[[str, str], RewrittenQuery] | None = None,
    reranker: Reranker | None = None,
    mode: Mode = "hybrid",
    pool: int = 100,
    top_k: int = 50,
    limit: int = 20,
    schools_last: bool = True,
    as_of: datetime | None = None,
) -> Results:
    rewritten = rewriter(request, profile) if rewriter else None
    text = rewritten.semantic_query if rewritten else request
    keywords = tuple(rewritten.keywords) if rewritten else keywords_of(request)
    if not kinds and rewritten:
        kinds = tuple(Kind(k) for k in rewritten.kinds)
    query = SearchQuery(text, latitude, longitude, radius_km, keywords, tuple(kinds))
    with tracer.start_as_current_span("embed query"):
        vector = embedder.query(text) if mode != "fulltext" else None
    with tracer.start_as_current_span("hybrid sql") as span:
        candidates = search(conn, query, vector, mode=mode, pool=pool, limit=top_k, as_of=as_of)
        span.set_attribute("radar.candidates", len(candidates))
    best = None
    if reranker and candidates:
        with tracer.start_as_current_span("rerank") as span:
            candidates = rerank(candidates, text, reranker, top_k)
            span.set_attribute("radar.best_score", candidates[0].extra["rerank"])
        if schools_last:
            candidates = demote_schools(candidates)
        best = candidates[0].extra["rerank"]
    confident = bool(candidates) and (best is None or best >= CONFIDENCE)
    return Results(query, rewritten, candidates[:limit], confident, best)
