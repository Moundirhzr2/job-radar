"""FastAPI application: JSON API under /api, the page at /."""

import gc
import os
import threading
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from .. import db, llm
from ..models import Kind
from ..sources.geo import Geocoder, GeocodingUnavailable
from ..telemetry import propagate, tracer

STATIC = Path(__file__).parent / "static"
DEFAULT_DATABASE_URL = "postgresql://radar:radar@localhost:5433/radar"
Status = Literal["to_apply", "sent", "followed_up", "interview", "offer", "rejected", "dropped"]


def connection(request: Request) -> Iterator[psycopg.Connection]:
    with request.app.state.pool.connection() as conn:
        yield conn


Conn = Annotated[psycopg.Connection, Depends(connection)]
Lat = Annotated[float, Query(ge=-90, le=90)]
Lon = Annotated[float, Query(ge=-180, le=180)]
# No radius: all of France. Half the Earth's circumference reaches every point, overseas
# departments included, so the same distance queries serve both.
Radius = Annotated[float | None, Query(gt=0, le=200)]
EVERYWHERE_KM = 20_000.0
RADAR_LIMIT = 5000  # offers on the map, closest first


def reach(radius_km: float | None) -> float:
    return EVERYWHERE_KM if radius_km is None else radius_km


Kinds = Annotated[list[Kind] | None, Query()]
Lang = Literal["fr", "en"]


def _lazy(factory: Callable[[], object]) -> Callable[[], object]:
    """Build a heavy object (a model) once, on first use, whichever request asks first."""
    lock, box = threading.Lock(), []

    def get():
        with lock:
            if not box:
                box.append(factory())
            return box[0]

    def drop():
        with lock:
            box.clear()

    get.drop = drop
    return get


@contextmanager
def card_for_the_llm(reranker) -> Iterator[None]:
    """A 4 GB card cannot hold the re-ranker and the local LLM: together, the LLM wrote 14
    tokens/s instead of 30. The re-ranker leaves for the answer and comes back right after."""
    drop = getattr(reranker, "drop", None)
    if drop is None or not llm.is_local(llm.MODEL):
        yield
        return
    drop()
    gc.collect()  # the ONNX session gives its memory back when the object really goes
    try:
        yield
    finally:
        threading.Thread(target=reranker, daemon=True).start()


def _embedder():
    from ..embed import Embedder

    return Embedder()


def _reranker():
    from ..rerank import Reranker

    return Reranker()


def _rewrite(request: str, profile: str):
    from ..rewrite import rewrite

    return rewrite(request, profile)


def _analyse(offer: str, profile: str, lang: str = "fr", on_partial=None):
    from ..fit import analyse

    return analyse(offer, profile, lang=lang, on_partial=on_partial)


def _draft(offer: str, contact: str, profile: str):
    from ..draft import write

    return write(offer, contact, profile)


def _allows_ai_input() -> Callable[[str], bool]:
    from ..sources.careers.fetch import PoliteFetcher

    fetcher = PoliteFetcher()  # keeps each site's robots.txt and Content-Signal once read
    return fetcher.allows_ai_input


@dataclass
class Services:
    """What the app needs from the outside world; tests replace each piece."""

    database_url: str = field(
        default_factory=lambda: os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    )
    profile_path: Path | None = field(
        default_factory=lambda: Path(os.environ.get("RADAR_PROFILE", "data/profile.md"))
    )
    geocoder: Geocoder = field(default_factory=Geocoder)
    embedder: Callable[[], object] = field(default_factory=lambda: _lazy(_embedder))
    reranker: Callable[[], object] = field(default_factory=lambda: _lazy(_reranker))
    rewrite: Callable[[str, str], object] | None = _rewrite
    analyse: Callable[..., object] = _analyse  # (offer, profile, lang, on_partial)
    draft: Callable[[str, str, str], object] = _draft
    allows_ai_input: Callable[[str], bool] = field(default_factory=_allows_ai_input)
    top_k: int = 50  # offers the re-ranker reads
    demo: bool = False  # the public demo (job_radar.demo): nothing can be written

    def profile(self) -> str:
        if self.profile_path and self.profile_path.exists():
            return self.profile_path.read_text(encoding="utf-8")
        return ""


def fail(status: int, code: str, message: str) -> HTTPException:
    """An error the page can name in its own language: a stable code, and a French sentence for
    whoever reads the API directly."""
    return HTTPException(status, {"code": code, "message": message})


# --- request bodies --------------------------------------------------------------------------


class ApplicationIn(BaseModel):
    offer_id: int | None = None
    siret: str | None = None
    company: str = ""
    title: str = ""
    url: str = ""
    status: Status = "to_apply"
    channel: str = ""
    contact: str = ""
    applied_on: date | None = None
    follow_up_on: date | None = None
    answered_on: date | None = None
    notes: str = ""


class ApplicationPatch(BaseModel):
    company: str | None = None
    title: str | None = None
    url: str | None = None
    status: Status | None = None
    channel: str | None = None
    contact: str | None = None
    applied_on: date | None = None
    follow_up_on: date | None = None
    answered_on: date | None = None
    notes: str | None = None


# --- JSON shapes -----------------------------------------------------------------------------


def _offer_json(o: db.RadarOffer) -> dict:
    return {
        "id": o.id,
        "source": o.source,
        "title": o.title,
        "company": o.company,
        "city": o.city,
        "kinds": o.kinds,
        "distance_km": round(o.distance_km, 1),
        "weekly_hours": o.weekly_hours,
        "precision": o.precision,
        "lat": o.latitude,
        "lon": o.longitude,
        "published_at": o.published_at.isoformat() if o.published_at else None,
        "url": o.url,
    }


def _places(offers: list[db.RadarOffer]) -> list[dict]:
    """Offers grouped by point: many are placed at the centre of their town."""
    groups: dict[tuple[float, float], list[db.RadarOffer]] = defaultdict(list)
    for o in offers:
        if o.latitude is not None and o.longitude is not None:
            groups[(round(o.latitude, 4), round(o.longitude, 4))].append(o)
    places = []
    for (lat, lon), items in groups.items():
        kinds = Counter(k for o in items for k in o.kinds)
        places.append(
            {
                "lat": lat,
                "lon": lon,
                "city": items[0].city,
                "count": len(items),
                "town_centre": all(o.precision == "town" for o in items),
                "kinds": dict(kinds),
                "ids": [o.id for o in items],
            }
        )
    return sorted(places, key=lambda p: -p["count"])


def _application_json(a: db.Application) -> dict:
    today = date.today()
    due = a.status in ("sent", "followed_up") and a.follow_up_on is not None
    return {
        "id": a.id,
        "offer_id": a.offer_id,
        "siret": a.siret,
        "company": a.company,
        "title": a.title,
        "url": a.url,
        "status": a.status,
        "channel": a.channel,
        "contact": a.contact,
        "applied_on": a.applied_on.isoformat() if a.applied_on else None,
        "follow_up_on": a.follow_up_on.isoformat() if a.follow_up_on else None,
        "answered_on": a.answered_on.isoformat() if a.answered_on else None,
        "follow_up_due": due and a.follow_up_on <= today,
        "notes": a.notes,
        "offer_open": a.offer_open,
        "updated_at": a.updated_at.isoformat(),
    }


def _stats(applications: list[db.Application]) -> dict:
    counts = Counter(a.status for a in applications)
    sent = sum(counts[s] for s in ("sent", "followed_up", "interview", "offer", "rejected"))
    answered = sum(counts[s] for s in ("interview", "offer", "rejected"))
    today = date.today()
    due = sum(
        1
        for a in applications
        if a.status in ("sent", "followed_up") and a.follow_up_on and a.follow_up_on <= today
    )
    return {
        "by_status": {s: counts[s] for s in db.STATUSES},
        "sent": sent,
        "answered": answered,
        "response_rate": round(answered / sent, 2) if sent else None,
        "follow_ups_due": due,
    }


def _requirement_json(r) -> dict:
    return r.model_dump() | {
        "evidence_found": r.evidence_found,
        "profile_evidence_found": r.profile_evidence_found,
        "note": r.note,
    }


# --- the app ---------------------------------------------------------------------------------


def create_app(services: Services | None = None) -> FastAPI:
    services = services or Services()
    with db.connect(services.database_url) as conn:
        db.init_schema(conn)
    pool = ConnectionPool(
        services.database_url,
        kwargs={"autocommit": True},
        configure=register_vector,
        min_size=1,
        max_size=4,
        open=True,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Load the models while the page opens, not on the first search (about 15 s on a
        # laptop CPU). A search arriving earlier waits for them; a failure is retried then.
        def warm():
            try:
                services.embedder()
                services.reranker()
            except Exception:
                pass

        threading.Thread(target=warm, daemon=True).start()
        yield
        pool.close()

    app = FastAPI(
        title="Job Radar",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        # FastAPI's own spans would record the query string, so the student's request: see traced().
        telemetry={"tracing": False, "metrics": False, "logs": False},
        lifespan=lifespan,
    )
    app.state.services = services
    app.state.pool = pool

    @app.middleware("http")
    async def traced(request: Request, call_next):
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        # Everyone shares the demo's database: only the stored analyses answer a POST.
        writes = request.method not in ("GET", "HEAD") and not request.url.path.endswith("/fit")
        if services.demo and writes:
            detail = {"code": "demo_read_only", "message": "La démo est en lecture seule."}
            return JSONResponse({"detail": detail}, 403)
        caller = propagate.extract(request.headers)
        with tracer.start_as_current_span(request.method, context=caller) as span:
            response = await call_next(request)
            if route := request.scope.get("route"):  # /api/offers/{offer_id}, never the query
                span.update_name(f"{request.method} {route.path}")
            span.set_attribute("http.response.status_code", response.status_code)
            return response

    rewrites: OrderedDict[tuple[str, str], object] = OrderedDict()
    rewrites_lock = threading.Lock()

    def rewrite_once(request_text: str, profile: str):
        """Claude reads a given request once: changing the radius or the contract kinds later
        searches again without paying for the same rewrite (kept for the last 64 requests)."""
        key = (" ".join(request_text.casefold().split()), sha256(profile.encode()).hexdigest())
        with rewrites_lock:
            if key in rewrites:
                rewrites.move_to_end(key)
                return rewrites[key]
        result = services.rewrite(request_text, profile)  # failures are not kept
        with rewrites_lock:
            rewrites[key] = result
            while len(rewrites) > 64:
                rewrites.popitem(last=False)
        return result

    def stored_offer(conn: psycopg.Connection, offer_id: int) -> db.StoredOffer:
        offer = db.get_offer(conn, str(offer_id))
        if offer is None:
            raise fail(404, "offer_not_found", "Offre introuvable.")
        return offer

    def refuses_ai(source: str, url: str) -> bool:
        return source != "france_travail" and not services.allows_ai_input(url)

    def check_ai_input(offer: db.StoredOffer) -> None:
        if refuses_ai(offer.source, offer.url):
            raise fail(
                403, "ai_input_refused", "Ce site refuse que ses pages servent d'entrée à une IA."
            )

    def profile_for_claude(offer: db.StoredOffer) -> str:
        profile = services.profile()
        if not profile.strip():
            raise fail(
                409,
                "profile_missing",
                "Ton profil manque : mets ton CV en texte dans data/profile.md.",
            )
        check_ai_input(offer)
        return profile

    @app.get("/api/towns")
    def towns(q: Annotated[str, Query(min_length=2, max_length=80)]):
        try:
            found = services.geocoder.search(q, limit=6)
        except GeocodingUnavailable:
            raise fail(
                503, "geocoding_unavailable", "La géolocalisation ne répond pas, réessaie."
            ) from None
        return [
            {
                "name": t.name,
                "insee": t.insee_code,
                "postal_codes": list(t.postal_codes),
                "lat": t.latitude,
                "lon": t.longitude,
            }
            for t in found
        ]

    @app.get("/api/coverage")
    def coverage(conn: Conn):
        """Towns with the most open offers, to start from when no town is chosen yet."""
        return [
            {"city": city, "count": count, "lat": lat, "lon": lon}
            for city, count, lat, lon in db.offer_towns(conn)
        ]

    @app.get("/api/density")
    def density(conn: Conn):
        """How many open offers in each cell of a grid over France: the picture of the home page."""
        cells = db.offer_density(conn)
        return {
            "total": conn.execute("SELECT count(*) FROM offers WHERE closed_at IS NULL").fetchone()[
                0
            ],
            "cells": [
                {
                    "lat": round(lat, 3),
                    "lon": round(lon, 3),
                    "count": count,
                    "city": city,
                    "town": [round(town_lat, 5), round(town_lon, 5)],
                }
                for lat, lon, count, city, town_lat, town_lon in cells
            ],
        }

    @app.get("/api/radar")
    def radar(conn: Conn, lat: Lat, lon: Lon, radius_km: Radius = None, kind: Kinds = None):
        offers = db.offers_within(conn, lat, lon, reach(radius_km), kind, limit=RADAR_LIMIT)
        return {
            "count": len(offers),
            "capped": len(offers) == RADAR_LIMIT,
            "offers": [_offer_json(o) for o in offers],
            "places": _places(offers),
        }

    @app.get("/api/employers")
    def employers(conn: Conn, lat: Lat, lon: Lon, radius_km: Radius = None):
        hiring = db.likely_employers(conn, lat, lon, reach(radius_km), limit=200)
        digital = db.companies_within(
            conn, lat, lon, min(reach(radius_km), 50), ["62", "63"], limit=500
        )
        return {
            "hiring": [
                {
                    "siret": e.siret,
                    "name": e.name,
                    "naf_code": e.naf_code,
                    "city": e.city,
                    "distance_km": round(e.distance_km, 1),
                    "rome": e.rome,
                    "score": round(e.score, 1),
                    "high_potential": e.is_high_potential,
                    "accepts_email": e.accepts_email,
                    "apply_url": e.apply_url,  # takes apprentices: La bonne alternance page
                    "lat": e.latitude,
                    "lon": e.longitude,
                    "fiche": f"https://annuaire-entreprises.data.gouv.fr/etablissement/{e.siret}",
                }
                for e in hiring
            ],
            "digital": [
                {
                    "siren": c.siren,
                    "name": c.name,
                    "naf_code": c.naf_code,
                    "city": c.city,
                    "distance_km": round(c.distance_km, 1),
                    "officers": c.officers,
                    "lat": c.latitude,
                    "lon": c.longitude,
                    "fiche": db.directory_url(c.siren),
                }
                for c in digital
            ],
        }

    @app.get("/api/search")
    def search(
        conn: Conn,
        q: Annotated[str, Query(min_length=2, max_length=300)],
        lat: Lat,
        lon: Lon,
        radius_km: Radius = None,
        kind: Kinds = None,
        rewrite: bool = True,
        rerank: bool = True,
        for_ai: bool = False,  # the MCP server: leave out the sites that refuse AI input
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ):
        from ..pipeline import CONFIDENCE, find

        profile = services.profile()
        notice = None
        rewriter = services.rewrite if rewrite and services.rewrite else None
        if rewriter:
            try:
                rewritten = rewrite_once(q, profile)
                rewriter = lambda request, prof: rewritten  # noqa: E731  (computed once)
            except Exception as exc:  # no key, no credit, no network: search without Claude
                rewriter = None
                notice = {"code": "rewrite_unavailable", "error": type(exc).__name__}
        results = find(
            conn,
            q,
            lat,
            lon,
            reach(radius_km),
            services.embedder(),
            kinds=kind or (),
            profile=profile,
            rewriter=rewriter,
            reranker=services.reranker() if rerank else None,
            limit=limit,
            top_k=services.top_k,
        )
        if for_ai:
            results.candidates = [c for c in results.candidates if not refuses_ai(c.source, c.url)]
        return {
            "query": {
                "text": results.query.text,
                "keywords": list(results.query.keywords),
                "kinds": [k.value for k in results.query.kinds],
                "rewritten": results.rewritten is not None,
            },
            "confident": results.confident,
            "best_score": results.best_score,
            "threshold": CONFIDENCE,
            "notice": notice,
            "results": [
                {
                    "id": c.id,
                    "source": c.source,
                    "title": c.title,
                    "company": c.company,
                    "city": c.city,
                    "kinds": c.kinds,
                    "distance_km": round(c.distance_km, 1),
                    "weekly_hours": c.weekly_hours,
                    "lat": c.latitude,
                    "lon": c.longitude,
                    "url": c.url,
                    "score": c.extra.get("rerank"),
                    "school": bool(c.school),
                    "weak": "rerank" in c.extra and c.extra["rerank"] < CONFIDENCE,
                }
                for c in results.candidates
            ],
        }

    @app.post("/api/card/free", status_code=204)
    def free_card():
        """radar agent, before its local model answers: the re-ranker leaves the graphics card.
        The next search loads it again."""
        if drop := getattr(services.reranker, "drop", None):
            drop()
            gc.collect()
        return Response(status_code=204)

    @app.get("/api/elsewhere")
    def elsewhere(
        q: Annotated[str, Query(min_length=2, max_length=300)],
        town: Annotated[str, Query(min_length=1, max_length=100)],
        radius_km: Radius = None,
        kind: Kinds = None,
    ):
        """The same search on the big job sites: links only, the radar reads none of them."""
        from ..elsewhere import links

        return [
            {"site": link.site, "url": link.url} for link in links(q, town, radius_km, kind or ())
        ]

    @app.get("/api/offers/{offer_id}")
    def offer(conn: Conn, offer_id: int, for_ai: bool = False):
        o = stored_offer(conn, offer_id)
        if for_ai:
            check_ai_input(o)
        tracked = conn.execute(
            "SELECT id FROM applications WHERE offer_id = %s ORDER BY id LIMIT 1", (offer_id,)
        ).fetchone()
        return {
            "id": o.id,
            "source": o.source,
            "title": o.title,
            "company": o.company,
            "city": o.city,
            "kinds": o.kinds,
            "weekly_hours": o.weekly_hours,
            "description": o.description,
            "url": o.url,
            "contact": o.contact,
            "closed": o.closed,
            "application_id": tracked[0] if tracked else None,
        }

    partial_fits: dict[tuple[int, str], dict] = {}  # analyses under way, first step done

    def _fit_json(result, cached: bool) -> dict:
        return {
            "summary": result.summary,
            "requirements": [_requirement_json(r) for r in result.requirements],
            "projects": [p.model_dump() for p in result.projects],
            "cached": cached,
        }

    @app.get("/api/offers/{offer_id}/fit/partial")
    def partial_fit(offer_id: int, lang: Lang = "fr"):
        """What an analysis under way already found, or null."""
        return partial_fits.get((offer_id, lang))

    @app.post("/api/offers/{offer_id}/fit")
    def fit(conn: Conn, offer_id: int, again: bool = False, lang: Lang = "fr"):
        from ..fit import fit_offer

        o = stored_offer(conn, offer_id)
        profile = profile_for_claude(o)
        key = (offer_id, lang)
        again = again and not services.demo

        def analyse(text, prof, lang):
            def first_step(fit):
                partial_fits[key] = _fit_json(fit, False)

            with card_for_the_llm(services.reranker):
                return services.analyse(text, prof, lang=lang, on_partial=first_step)

        try:
            result, cached = fit_offer(conn, o, profile, analyse, again=again, lang=lang)
        except Exception as exc:
            if services.demo:
                raise fail(404, "demo_no_fit", "Pas d'analyse préparée pour cette offre.") from exc
            raise fail(502, "fit_failed", f"Analyse impossible ({type(exc).__name__}).") from exc
        finally:
            partial_fits.pop(key, None)
        return _fit_json(result, cached)

    @app.post("/api/offers/{offer_id}/draft")
    def draft(conn: Conn, offer_id: int):
        from ..fit import offer_text

        o = stored_offer(conn, offer_id)
        if o.closed:
            raise fail(410, "offer_closed", "Cette offre n'est plus en ligne.")
        profile = profile_for_claude(o)
        text = offer_text(o.title, o.company, o.city, o.kinds, o.weekly_hours, o.description)
        try:
            with card_for_the_llm(services.reranker):
                result = services.draft(text, o.contact, profile)
        except Exception as exc:
            raise fail(
                502, "draft_failed", f"Brouillon impossible ({type(exc).__name__})."
            ) from exc
        return {
            "subject": result.subject,
            "body": result.body,
            "facts": [f.model_dump() | {"found": f.found} for f in result.facts],
            "contact": o.contact,
            "url": o.url,
        }

    @app.get("/api/applications")
    def applications(conn: Conn):
        items = db.list_applications(conn)
        return {"applications": [_application_json(a) for a in items], "stats": _stats(items)}

    @app.post("/api/applications", status_code=201)
    def add_application(conn: Conn, body: ApplicationIn):
        values = body.model_dump(exclude_unset=True)
        if not values.get("offer_id") and not (values.get("company") or "").strip():
            raise fail(422, "company_required", "Une offre, ou au moins le nom de l'entreprise.")
        try:
            return _application_json(db.add_application(conn, **values))
        except ValueError as exc:
            raise fail(422, "invalid_application", str(exc)) from None

    @app.patch("/api/applications/{application_id}")
    def update_application(conn: Conn, application_id: int, body: ApplicationPatch):
        updated = db.update_application(conn, application_id, **body.model_dump(exclude_unset=True))
        if updated is None:
            raise fail(404, "application_not_found", "Candidature introuvable.")
        return _application_json(updated)

    @app.delete("/api/applications/{application_id}", status_code=204)
    def delete_application(conn: Conn, application_id: int):
        if not db.delete_application(conn, application_id):
            raise fail(404, "application_not_found", "Candidature introuvable.")
        return Response(status_code=204)

    @app.get("/", include_in_schema=False)
    def index():
        page = (STATIC / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(page.replace("<body ", "<body data-demo ") if services.demo else page)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
