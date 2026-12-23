"""Measure retrieval quality before trusting it.

Method (standard in information retrieval):
1. A few real requests (eval/queries.json).
2. Pooling: for each request, the top results of every pipeline configuration are merged into
   one pool; only pooled offers can be judged, so a configuration that finds new offers adds
   them to the pool (judge them too before comparing).
3. Judgments by the student himself (relevant / not relevant / unsure), keyed by the offer's
   identifier at its source, so they survive a database reload.
4. Per configuration, averaged over requests:
   - nDCG@10: are the relevant offers at the top? (1 = perfect order)
   - MRR@10: how high is the first relevant offer? (1 = first, 0.5 = second...)
   - P@10: share of relevant offers in the first 10
   - Recall@50: share of all known relevant offers found in the first 50 (what re-ranking can
     still promote)
   Offers judged "unsure" are left out of every measure.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .pipeline import find

# name -> (mode, rewrite, rerank, schools last)
CONFIGS: dict[str, tuple[str, bool, bool, bool]] = {
    "mots-clés seuls": ("fulltext", False, False, False),
    "vecteurs seuls": ("vector", False, False, False),
    "hybride": ("hybrid", False, False, False),
    "hybride + re-ranking": ("hybrid", False, True, False),
    "hybride + re-ranking + écoles": ("hybrid", False, True, True),
    "réécriture + hybride": ("hybrid", True, False, False),
    "réécriture + hybride + re-ranking": ("hybrid", True, True, False),
}


@dataclass(frozen=True)
class EvalQuery:
    id: str
    request: str
    town: str
    radius_km: float
    label: str = ""  # short name shown to the judge


def load_queries(path: Path) -> list[EvalQuery]:
    return [EvalQuery(**q) for q in json.loads(path.read_text(encoding="utf-8"))]


def item_key(query_id: str, source: str, source_id: str) -> str:
    """Stable id of a (request, offer) pair, usable as a document id."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", f"{query_id}__{source}__{source_id}")


def ranked_keys(conn, query: EvalQuery, results) -> list[str]:
    ids = [c.id for c in results.candidates]
    if not ids:
        return []
    rows = dict(
        (i, (s, sid))
        for i, s, sid in conn.execute(
            "SELECT id, source, source_id FROM offers WHERE id = ANY(%s)", (ids,)
        )
    )
    return [item_key(query.id, *rows[i]) for i in ids if i in rows]


def run_config(
    conn,
    query: EvalQuery,
    name: str,
    town,
    embedder,
    reranker,
    rewriter,
    profile: str,
    depth: int,
    as_of: datetime | None = None,
):
    mode, use_rewrite, use_rerank, schools_last = CONFIGS[name]
    results = find(
        conn,
        query.request,
        town.latitude,
        town.longitude,
        query.radius_km,
        embedder,
        profile=profile,
        rewriter=rewriter if use_rewrite else None,
        reranker=reranker if use_rerank else None,
        mode=mode,
        limit=depth,
        schools_last=schools_last,
        as_of=as_of,
    )
    return results


# --- judgments -----------------------------------------------------------------------------

JUDGES = ("moundir", "claude")


def import_labels(path: Path) -> dict[str, dict]:
    """Judgments exported from a labeling page: a directory with one {label, by?, note?}
    document per offer, or one file {key: {label, by?, note?}} (radar eval page).

    A judgment without `by` is the student's own; Claude's carry `by: "claude"` and the reason.
    """
    if path.is_file():
        documents = json.loads(path.read_text(encoding="utf-8")).items()
    else:
        documents = (
            (f.stem, json.loads(f.read_text("utf-8"))) for f in sorted(path.glob("*.json"))
        )
    out = {}
    for key, body in documents:
        if body.get("label") not in ("yes", "no", "unsure"):
            continue
        entry = {"label": body["label"], "by": body.get("by") or JUDGES[0]}
        if body.get("note"):
            entry["note"] = body["note"]
        out[key] = entry
    return dict(sorted(out.items()))


def load_labels(path: Path) -> dict[str, str]:
    """{key: label} from eval/labels.json, which keeps who judged each offer and why."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {k: v["label"] if isinstance(v, dict) else v for k, v in raw.items()}


def withdrawn(conn, query_ids: Sequence[str]) -> set[str]:
    """Keys of offers that left the radar: no configuration can find them any more, so their
    judgments must not count (a withdrawn relevant offer would lower every score alike)."""
    rows = conn.execute("SELECT source, source_id FROM offers WHERE closed_at IS NOT NULL")
    return {item_key(q, s, sid) for s, sid in rows for q in query_ids}


# --- measures ------------------------------------------------------------------------------


def judged(ranking: Sequence[str], labels: dict[str, str]) -> list[str]:
    """The ranking without unsure / unjudged offers (they count neither for nor against)."""
    return [k for k in ranking if labels.get(k) in ("yes", "no")]


def ndcg_at(ranking: Sequence[str], labels: dict[str, str], relevant_total: int, k: int = 10):
    gains = [1.0 if labels[key] == "yes" else 0.0 for key in judged(ranking, labels)[:k]]
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
    ideal = sum(1 / math.log2(i + 2) for i in range(min(relevant_total, k)))
    return dcg / ideal if ideal else None


def mrr_at(ranking: Sequence[str], labels: dict[str, str], k: int = 10) -> float:
    for i, key in enumerate(judged(ranking, labels)[:k], 1):
        if labels[key] == "yes":
            return 1 / i
    return 0.0


def precision_at(ranking: Sequence[str], labels: dict[str, str], k: int = 10) -> float | None:
    top = judged(ranking, labels)[:k]
    return sum(labels[key] == "yes" for key in top) / len(top) if top else None


def recall_at(ranking: Sequence[str], relevant: set[str], k: int = 50) -> float | None:
    return len(relevant & set(ranking[:k])) / len(relevant) if relevant else None


@dataclass
class Row:
    config: str
    ndcg10: float | None
    mrr10: float | None
    p10: float | None
    recall50: float | None
    queries: int


def _mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def score(rankings: dict[str, dict[str, list[str]]], labels: dict[str, str]) -> list[Row]:
    """`rankings[config][query_id]` is a ranked list of item keys (top 50)."""
    rows = []
    for config, per_query in rankings.items():
        n, m, p, r = [], [], [], []
        for query_id, ranking in per_query.items():
            prefix = f"{query_id}__"
            relevant = {k for k, v in labels.items() if k.startswith(prefix) and v == "yes"}
            if not relevant:
                continue  # a request with no relevant offer cannot rank anything
            n.append(ndcg_at(ranking, labels, len(relevant)))
            m.append(mrr_at(ranking, labels))
            p.append(precision_at(ranking, labels))
            r.append(recall_at(ranking, relevant))
        rows.append(Row(config, _mean(n), _mean(m), _mean(p), _mean(r), len(n)))
    return rows


def paired_gain(
    rankings: dict[str, dict[str, list[str]]],
    labels: dict[str, str],
    before: str,
    after: str,
    draws: int = 10_000,
) -> tuple[float, float, float, int, int, int]:
    """nDCG@10 gained by `after` over `before` on the same requests: mean, 95 % bootstrap
    interval, and how many requests got better, equal, worse. With a handful of requests an
    average alone says little: the interval shows how much of it could be luck."""
    one = {
        c: {q: score({c: {q: r}}, labels)[0].ndcg10 for q, r in rankings[c].items()}
        for c in (before, after)
    }
    gains = [one[after][q] - v for q, v in one[before].items() if v is not None]
    rng = random.Random(0)
    means = sorted(sum(rng.choices(gains, k=len(gains))) / len(gains) for _ in range(draws))
    better, worse = sum(g > 1e-9 for g in gains), sum(g < -1e-9 for g in gains)
    low, high = means[int(draws * 0.025)], means[int(draws * 0.975)]
    return sum(gains) / len(gains), low, high, better, len(gains) - better - worse, worse


def to_markdown(rows: Sequence[Row]) -> str:
    def f(v):
        return "–" if v is None else f"{v:.2f}"

    lines = [
        "| Configuration | nDCG@10 | MRR@10 | P@10 | Rappel@50 |",
        "|---|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {r.config} | {f(r.ndcg10)} | {f(r.mrr10)} | {f(r.p10)} | {f(r.recall50)} |"
        for r in rows
    ]
    return "\n".join(lines)


Rewriter = Callable[[str, str], object]


# --- running the configurations --------------------------------------------------------------


class CachedRewriter:
    """Claude's rewrites saved to a file: the evaluation is reproducible and pays only once."""

    def __init__(self, path: Path, rewrite_fn):
        self.path = path
        self.rewrite_fn = rewrite_fn
        self.cache = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def __call__(self, request: str, profile: str):
        from .rewrite import RewrittenQuery

        if request not in self.cache:
            self.cache[request] = self.rewrite_fn(request, profile).model_dump()
            self.path.write_text(
                json.dumps(self.cache, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
            )
        return RewrittenQuery(**self.cache[request])


@dataclass
class Collected:
    rankings: dict[str, dict[str, list[str]]]  # config -> request -> ranked item keys
    items: dict[str, dict]  # what each ranked offer looks like
    rerank: dict[str, float]  # item key -> best re-ranking score it received
    best: dict[tuple[str, str], float]  # (config, request) -> score of its best offer

    def renamed(self, suffix: str) -> Collected:
        """The same results with each configuration named after the model that rewrote."""
        name = lambda c: f"{c} ({suffix})"  # noqa: E731
        items = {
            k: v | {"found_by": [name(c) for c in v["found_by"]]} for k, v in self.items.items()
        }
        rankings = {name(c): r for c, r in self.rankings.items()}
        return Collected(
            rankings, items, self.rerank, {(name(c), q): s for (c, q), s in self.best.items()}
        )

    def merged(self, other: Collected) -> Collected:
        """Two collections as one: configurations side by side, one pool of offers to judge."""
        items = {k: dict(v) for k, v in self.items.items()}
        for k, v in other.items.items():
            items[k] = (
                items[k] | {"found_by": items[k]["found_by"] + v["found_by"]} if k in items else v
            )
        rerank = self.rerank | {k: max(s, self.rerank.get(k, 0.0)) for k, s in other.rerank.items()}
        return Collected(self.rankings | other.rankings, items, rerank, self.best | other.best)


def collect(
    conn,
    queries: Sequence[EvalQuery],
    towns: dict,
    embedder,
    reranker,
    rewriter,
    profile: str,
    configs: Sequence[str],
    depth: int = 50,
    as_of: datetime | None = None,
) -> Collected:
    """Rankings per configuration and request, and what each ranked offer looks like."""
    rankings: dict[str, dict[str, list[str]]] = {c: {} for c in configs}
    items: dict[str, dict] = {}
    rerank: dict[str, float] = {}
    best: dict[tuple[str, str], float] = {}
    for q in queries:
        for name in configs:
            res = run_config(
                conn, q, name, towns[q.town], embedder, reranker, rewriter, profile, depth, as_of
            )
            keys = ranked_keys(conn, q, res)
            rankings[name][q.id] = keys
            if res.best_score is not None:
                best[(name, q.id)] = res.best_score
            for key, c in zip(keys, res.candidates, strict=True):
                if "rerank" in c.extra:
                    rerank[key] = max(rerank.get(key, 0.0), c.extra["rerank"])
                items.setdefault(
                    key,
                    {
                        "key": key,
                        "query_id": q.id,
                        "request": q.request,
                        "title": c.title,
                        "company": c.company,
                        "city": c.city,
                        "kinds": c.kinds,
                        "distance_km": round(c.distance_km, 1),
                        "excerpt": c.description[:600],
                        "url": c.url,
                        "found_by": [],
                    },
                )["found_by"].append(name)
    return Collected(rankings, items, rerank, best)


@dataclass
class Calibration:
    answered_floor: tuple[float, str, str] | None  # lowest best score of a request with answers
    empty_ceiling: tuple[float, str, str] | None  # highest best score of a request without any
    lowest_relevant: float | None  # lowest score of a relevant offer, at any rank
    rows: list[tuple[float, float, float, int]]  # threshold, precision, recall, offers kept


def calibration(
    rerank: dict[str, float],
    best: dict[tuple[str, str], float],
    labels: dict[str, str],
    thresholds: Sequence[float] = (0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5),
) -> Calibration:
    """What the re-ranking score says about relevance, on the judged offers.

    The confidence threshold decides on the best offer of a search. It is safe when it lies
    between the best score of every request that has relevant offers (answered_floor) and the
    best score of the requests that have none (empty_ceiling): then the radar answers the first
    and says "nothing convincing" for the second. rows give, for each threshold t, the
    precision and recall of "score >= t" as a relevance signal on single offers.
    """
    answered = {k.split("__")[0] for k, v in labels.items() if v == "yes"}
    with_answers = [(s, c, q) for (c, q), s in best.items() if q in answered]
    without = [(s, c, q) for (c, q), s in best.items() if q not in answered]
    judged = {k: s for k, s in rerank.items() if labels.get(k) in ("yes", "no")}
    relevant = [s for k, s in judged.items() if labels[k] == "yes"]
    rows = []
    for t in thresholds:
        kept = [k for k, s in judged.items() if s >= t]
        tp = sum(labels[k] == "yes" for k in kept)
        recall = tp / len(relevant) if relevant else 0.0
        rows.append((t, tp / len(kept) if kept else 0.0, recall, len(kept)))
    return Calibration(
        min(with_answers) if with_answers else None,
        max(without) if without else None,
        min(relevant) if relevant else None,
        rows,
    )


def pool(
    rankings: dict[str, dict[str, list[str]]], items: dict[str, dict], depth: int = 10
) -> list[dict]:
    """The offers to judge: the union of every configuration's top `depth` per request."""
    keys: list[str] = []
    for per_query in rankings.values():
        for ranking in per_query.values():
            keys.extend(ranking[:depth])
    return [items[k] for k in dict.fromkeys(keys)]


def sheets(queries: Sequence[EvalQuery], to_judge: Sequence[dict]) -> dict[str, dict]:
    """One judging sheet per request, made blind: no configuration names, and the offers in a
    fixed pseudo-random order, so the judge cannot tell which method found which offer."""
    hidden = {"found_by", "query_id", "request"}
    out = {}
    for position, q in enumerate(queries):
        items = [
            {k: v for k, v in it.items() if k not in hidden}
            for it in to_judge
            if it["query_id"] == q.id
        ]
        items.sort(key=lambda it: hashlib.sha256(it["key"].encode()).hexdigest())
        out[q.id] = {
            "label": q.label or q.id,
            "request": q.request,
            "town": q.town,
            "radius_km": q.radius_km,
            "position": position,
            "items": items,
        }
    return out


# --- the generation: what the model says an offer asks for -----------------------------------


@dataclass(frozen=True)
class FitScore:
    """One analysis against the list written by hand from the offer (eval/requirements.json)."""

    found: int  # requirements of the list the model found
    expected: int
    right: int  # requirements given that the offer does ask for
    given: int
    repeated: int
    false_covered: int  # shown as acquired for something the offer never asks for
    covered: int


def score_fit(requirements, must: Sequence[str], also: Sequence[str]) -> FitScore:
    from .local_fit import _plain

    def matches(pattern: str, skill: str) -> bool:
        plain = _plain(skill)
        return bool(re.search(pattern, plain) or re.search(pattern, skill.casefold()))

    skills = [r.skill for r in requirements]
    asked = [any(matches(p, s) for p in (*must, *also)) for s in skills]
    covered = [ok for r, ok in zip(requirements, asked, strict=True) if r.status == "covered"]
    return FitScore(
        found=sum(any(matches(p, s) for s in skills) for p in must),
        expected=len(must),
        right=sum(asked),
        given=len(skills),
        repeated=len(skills) - len({_plain(s) for s in skills}),
        false_covered=covered.count(False),
        covered=len(covered),
    )
