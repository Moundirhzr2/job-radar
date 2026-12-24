"""Command line: set the radar on a town and see what is around.

radar companies --town Mulhouse --radius 15 --naf 62,63
radar careers https://groupeoci.teamtailor.com/jobs
radar feed recruitee amiparis
radar offers --town Mulhouse --radius 30 --kind internship apprenticeship
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from datetime import datetime

import truststore
from dotenv import load_dotenv

from . import db, llm, telemetry
from .models import Kind
from .sources.careers.ats import Board, fetch_board
from .sources.careers.fetch import PoliteFetcher
from .sources.careers.site import read_career_site
from .sources.companies import HEADCOUNT_LABEL, CompanyDirectory
from .sources.france_travail import DEPARTEMENTS, CredentialsError, FranceTravail
from .sources.geo import Geocoder, GeocodingUnavailable, find_towns, place
from .sources.la_bonne_boite import ROME_FIELDS, LaBonneBoite

DEFAULT_DATABASE_URL = "postgresql://radar:radar@localhost:5433/radar"
KIND_LABELS = {
    "internship": "stage",
    "apprenticeship": "alternance",
    "student_job": "job étudiant",
    "job": "emploi",
}


def _connect():
    conn = db.connect(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL))
    db.init_schema(conn)
    return conn


def _town(name: str):
    try:
        towns = find_towns(name, limit=1)
    except GeocodingUnavailable:
        sys.exit("Les services de géolocalisation ne répondent pas. Réessayez dans un instant.")
    if not towns:
        sys.exit(f"Commune introuvable : {name}")
    return towns[0]


def cmd_companies(args) -> None:
    town = _town(args.town)
    directory = CompanyDirectory()
    conn = _connect()
    n = db.upsert_companies(
        conn, directory.near(town.latitude, town.longitude, args.radius, args.sections, args.max)
    )
    naf = [p.strip() for p in args.naf.split(",")] if args.naf else None
    rows = db.companies_within(conn, town.latitude, town.longitude, args.radius, naf)
    print(f"{n} employeurs lus autour de {town.name} ({args.radius} km), {len(rows)} affichés.\n")
    for c in rows:
        size = HEADCOUNT_LABEL.get(c.headcount_range, "effectif inconnu")
        print(f"{c.distance_km:5.1f} km  {c.name[:50]:50}  {c.naf_code:7} {size:14} {c.city}")
        for officer in c.officers:
            print(f"{'':10}dirigeant : {officer}")


def _store(offers, label: str) -> None:
    geocoder = Geocoder()
    placing = place(offers, geocoder)
    conn = _connect()
    report = db.upsert_offers(conn, offers)
    print(
        f"{label} : {len(offers)} offres — {report.inserted} nouvelles, "
        f"{report.updated} modifiées, {report.unchanged} inchangées. "
        f"{placing.placed} placées au centre de leur commune, "
        f"{placing.unplaced} hors de France ou lieu inconnu."
    )
    retried = _place_pending(conn, geocoder)
    if placing.unavailable or retried:
        print(
            "Géolocalisation indisponible pour certaines offres : nouvel essai au prochain passage."
        )


def _place_pending(conn, geocoder: Geocoder) -> int:
    """Retry offers saved without a position. Returns how many are still waiting."""
    waiting = 0
    for offer_id, city, postal_code, country in db.unplaced_offers(conn):
        try:
            town = geocoder.locate(city, postal_code, country)
        except GeocodingUnavailable:
            waiting += 1
            continue
        if town:
            db.set_location(conn, offer_id, town.latitude, town.longitude)
    conn.commit()
    return waiting


def cmd_careers(args) -> None:
    report = read_career_site(PoliteFetcher(), args.url, max_job_pages=args.max_pages)
    if report.skipped:
        print(f"Non lues (interdites par robots.txt) : {len(report.skipped)}")
    _store(report.offers, args.url)


def cmd_feed(args) -> None:
    fetcher = PoliteFetcher()
    board = Board(args.provider, args.identifier, args.region)
    _store(
        fetch_board(board, lambda url: fetcher.get(url).json()),
        f"{args.provider}/{args.identifier}",
    )


def cmd_francetravail(args) -> None:
    if args.refresh:
        return _refresh_france_travail()
    if args.france:
        return _france_travail_everywhere(args)
    if not args.town:
        sys.exit(
            "Indiquer une commune (--town), --france pour toute la France, "
            "ou --refresh pour relire les offres connues."
        )
    town = _town(args.town)
    kinds = [Kind(k) for k in args.kind] if args.kind else [None]
    ft = FranceTravail()
    offers = []
    try:
        for kind in kinds:
            offers.extend(ft.search(town.insee_code, args.radius, kind, args.keywords, args.max))
    except CredentialsError as exc:
        sys.exit(str(exc))
    _store(offers, f"France Travail autour de {town.name} ({args.radius:g} km)")


def _france_travail_everywhere(args) -> None:
    """All of France, one département at a time: each one is saved before the next is read."""
    kinds = [Kind(k) for k in args.kind] if args.kind else [None]
    ft = FranceTravail()
    try:
        for departement in DEPARTEMENTS:
            offers = []
            for kind in kinds:
                offers.extend(ft.search_departement(departement, kind, args.keywords))
            if offers:
                _store(offers, f"France Travail, département {departement}")
    except CredentialsError as exc:
        sys.exit(str(exc))


def cmd_lba(args) -> None:
    """Every apprenticeship offer of La bonne alternance; offers gone from the export close."""
    from pathlib import Path

    from .sources import la_bonne_alternance as lba

    path = Path(args.file) if args.file else Path("data/lba_export.json")
    if not args.file:
        try:
            built = lba.download_export(path)
        except lba.TokenMissing as exc:
            sys.exit(str(exc))
        print(f"Export La bonne alternance du {built:%d/%m/%Y %H:%M} téléchargé.")
    romes = set(ROME_FIELDS[args.field])
    seen, batch, recruiters = set(), [], []
    for raw in lba.entries(path):
        try:
            offer, recruiter = lba.to_offer(raw), lba.to_recruiter(raw, romes)
        except (KeyError, TypeError, AttributeError):  # one malformed entry must not stop the rest
            continue
        if recruiter:
            recruiters.append(recruiter)
        if offer:
            seen.add(offer.source_id)
            batch.append(offer)
        if len(batch) == 2000:
            _store(batch, "La bonne alternance")
            batch = []
    if batch:
        _store(batch, "La bonne alternance")
    conn = _connect()
    gone = [i for i in db.open_offer_ids(conn, lba.SOURCE) if i not in seen]
    print(f"{db.close_offers(conn, lba.SOURCE, gone)} offres retirées : plus dans l'export.")
    count = db.replace_apprentice_recruiters(conn, recruiters)
    print(f"{count} entreprises prennent des alternants en {args.field} sans offre publiée.")
    if not args.file:
        path.unlink()  # about 600 MB, rebuilt every night


def _refresh_france_travail() -> None:
    """Re-read every known France Travail offer: current text and hours, or withdrawn."""
    conn = _connect()
    ids = db.open_offer_ids(conn, "france_travail")
    ft = FranceTravail()
    offers, gone = [], []
    try:
        for i, offer_id in enumerate(ids, 1):
            offer = ft.get(offer_id)
            if offer is None:
                gone.append(offer_id)
            else:
                offers.append(offer)
            if i % 250 == 0:
                print(f"  {i}/{len(ids)} offres relues", flush=True)
    except CredentialsError as exc:
        sys.exit(str(exc))
    _store(offers, "France Travail, offres relues")
    print(f"{db.close_offers(conn, 'france_travail', gone)} offres retirées : plus en ligne.")


def cmd_hiring(args) -> None:
    town = _town(args.town)
    romes = ROME_FIELDS.get(args.field) or [r.strip() for r in args.field.split(",")]
    lbb = LaBonneBoite()
    conn = _connect()
    try:
        for rome in romes:
            db.upsert_hiring(conn, lbb.search(rome, town.latitude, town.longitude, args.radius))
    except CredentialsError as exc:
        sys.exit(str(exc))
    rows = db.likely_employers(conn, town.latitude, town.longitude, args.radius, romes)
    print(
        f"{len(rows)} entreprises susceptibles de recruter ({', '.join(romes)}) "
        f"à moins de {args.radius:g} km de {town.name}, par potentiel d'embauche :\n"
    )
    for e in rows:
        flags = " ★ fort potentiel" if e.is_high_potential else ""
        flags += " · candidature spontanée par e-mail acceptée" if e.accepts_email else ""
        print(f"{e.score:6.1f}  {e.name[:45]:45} {e.distance_km:5.1f} km  {e.city}{flags}")
        print(f"{'':8}fiche : https://annuaire-entreprises.data.gouv.fr/etablissement/{e.siret}")


def cmd_index(args) -> None:
    from .embed import Embedder, offer_text

    conn = _connect()
    print(f"{db.mark_schools(conn)} nouvelles offres publiées par une école pour sa formation.")
    todo = db.offers_to_embed(conn)
    if not todo:
        print("Toutes les offres sont déjà indexées.")
        return
    embedder = Embedder(gpu=True)  # alone in this process: the card holds it
    done = 0
    for start in range(0, len(todo), 64):
        batch = todo[start : start + 64]
        vectors = embedder.passages([offer_text(t, c, city, k, d) for _, t, c, city, k, d in batch])
        db.set_embeddings(conn, [(row[0], v) for row, v in zip(batch, vectors, strict=True)])
        done += len(batch)
        print(f"  {done}/{len(todo)} offres indexées")


def _hours(weekly_hours: float | None) -> str:
    return f", {weekly_hours:g} h/semaine" if weekly_hours else ""


def cmd_search(args) -> None:
    from pathlib import Path

    from .embed import Embedder
    from .pipeline import CONFIDENCE, find
    from .rerank import Reranker
    from .rewrite import rewrite

    profile = Path(args.profile).read_text(encoding="utf-8") if args.profile else ""
    rewritten = rewrite(args.request, profile) if args.rewrite else None
    town_name = args.town or (rewritten.town if rewritten else None)
    if not town_name:
        sys.exit("Indiquer une commune (--town), ou la nommer dans la demande.")
    town = _town(town_name)
    radius = args.radius or (rewritten.radius_km if rewritten and rewritten.radius_km else 30)
    results = find(
        _connect(),
        args.request,
        town.latitude,
        town.longitude,
        radius,
        Embedder(),
        kinds=[Kind(k) for k in args.kind or ()],
        profile=profile,
        rewriter=(lambda request, prof: rewritten) if rewritten else None,
        reranker=Reranker() if args.rerank else None,
        mode=args.mode,
        limit=args.n,
    )
    q = results.query
    print(f"Recherche : « {q.text} » autour de {town.name} ({radius:g} km)")
    if q.keywords:
        print(f"Mots-clés : {', '.join(q.keywords)}")
    if q.kinds:
        print(f"Contrats : {', '.join(KIND_LABELS[k.value] for k in q.kinds)}")
    print()
    if not results.confident:
        best = (
            f" (meilleur score {results.best_score:.2f} < {CONFIDENCE})"
            if results.best_score
            else ""
        )
        print(
            f"Pas assez d'offres pertinentes pour cette demande{best}. "
            "Élargir le rayon ou la demande.\n"
        )
    weak_shown = False
    for i, c in enumerate(results.candidates, 1):
        if results.confident and c.extra.get("rerank", 1.0) < CONFIDENCE and not weak_shown:
            print(f"\n— Moins convaincantes (score < {CONFIDENCE}) —")
            weak_shown = True
        score = f"{c.extra['rerank']:.2f}" if "rerank" in c.extra else f"{c.score:.3f}"
        what = ", ".join(KIND_LABELS[k] for k in c.kinds) + _hours(c.weekly_hours)
        print(f"{i:2}. [{score}] {c.title[:70]}  ({what}, {c.distance_km:.0f} km)")
        print(f"      #{c.id} — {c.company or '?'} — {c.city} — {c.url}")


def cmd_explain(args) -> None:
    from pathlib import Path

    from .embed import Embedder
    from .explain import explain
    from .fit import analyse
    from .rerank import Reranker
    from .rewrite import rewrite

    profile = Path(args.profile).read_text(encoding="utf-8") if args.profile else ""
    report = explain(
        _connect(),
        args.request,
        _town(args.town),
        args.radius or 20_000,  # no radius: all of France
        Embedder(),
        Reranker(),
        rewrite if args.rewrite else None,
        profile,
        analyse if args.fit and profile else None,
        llm.MODEL,
    )
    print(report)
    if args.out:
        Path(args.out).write_text(report + "\n", "utf-8")


def _eval_setup(args):
    from pathlib import Path

    from .embed import Embedder
    from .evaluate import CachedRewriter, load_queries
    from .rerank import Reranker
    from .rewrite import rewrite

    queries = load_queries(Path(args.queries))
    towns = {name: _town(name) for name in {q.town for q in queries}}
    profile = Path(args.profile).read_text(encoding="utf-8") if args.profile else ""
    # One rewriter per model compared (Claude, or local models), each with its own cache.
    path = Path(args.rewrites)
    rewriters = {}
    for model in args.llm:
        label = model.removeprefix("ollama:")
        cache = (
            path if len(args.llm) == 1 else path.with_stem(f"{path.stem}-{label}".replace(":", "-"))
        )
        rewriter = CachedRewriter(cache, lambda r, p, model=model: rewrite(r, p, model=model))
        try:
            for q in queries:
                rewriter(q.request, profile)
        except Exception as exc:  # no credit, no key, network: evaluate without this model
            print(f"Réécriture indisponible avec {label} ({type(exc).__name__}).")
            continue
        rewriters[label] = rewriter
    return queries, towns, profile, rewriters, Embedder(), Reranker()


def _collect_all(
    conn, queries, towns, profile, rewriters, embedder, reranker, depth=50, as_of=None
):
    """Every configuration: those without rewriting once, the others once per model."""
    from .evaluate import CONFIGS, collect

    plain = [c for c in CONFIGS if not CONFIGS[c][1]]
    rewritten = [c for c in CONFIGS if CONFIGS[c][1]]
    found = collect(conn, queries, towns, embedder, reranker, None, profile, plain, depth, as_of)
    for label, rewriter in rewriters.items():
        part = collect(
            conn, queries, towns, embedder, reranker, rewriter, profile, rewritten, depth, as_of
        )
        found = found.merged(part.renamed(label) if len(rewriters) > 1 else part)
    return found


def cmd_eval_pool(args) -> None:
    import json
    from pathlib import Path

    from .evaluate import pool, sheets

    queries, towns, profile, rewriters, embedder, reranker = _eval_setup(args)
    found = _collect_all(
        _connect(), queries, towns, profile, rewriters, embedder, reranker, args.depth, args.as_of
    )
    to_judge = pool(found.rankings, found.items, args.depth)
    Path(args.out).write_text(json.dumps(to_judge, ensure_ascii=False, indent=1) + "\n", "utf-8")
    out = Path(args.sheets)
    out.mkdir(parents=True, exist_ok=True)
    for query_id, sheet in sheets(queries, to_judge).items():
        (out / f"{query_id}.json").write_text(json.dumps(sheet, ensure_ascii=False), "utf-8")
    per_query = {q.id: sum(i["query_id"] == q.id for i in to_judge) for q in queries}
    print(f"{len(to_judge)} offres à juger ({per_query}), écrites dans {args.out} et {out}/")


def cmd_eval_score(args) -> None:
    from pathlib import Path

    from .evaluate import calibration, load_labels, paired_gain, score, to_markdown, withdrawn
    from .pipeline import CONFIDENCE

    queries, towns, profile, rewriters, embedder, reranker = _eval_setup(args)
    conn = _connect()
    labels = load_labels(Path(args.labels))
    gone = set() if args.as_of else withdrawn(conn, [q.id for q in queries]) & set(labels)
    labels = {k: v for k, v in labels.items() if k not in gone}
    if gone:
        print(f"{len(gone)} jugements ignorés : offres retirées depuis par l'employeur.\n")
    found = _collect_all(
        conn, queries, towns, profile, rewriters, embedder, reranker, as_of=args.as_of
    )
    rankings = found.rankings
    unjudged = {k for per_q in rankings.values() for r in per_q.values() for k in r[:10]} - set(
        labels
    )
    print(to_markdown(score(rankings, labels)))
    steps = ["hybride", "hybride + re-ranking", "hybride + re-ranking + écoles"]
    print("\nGain de nDCG@10 par étape, sur les mêmes demandes (intervalle à 95 %) :")
    for before, after in zip(steps, steps[1:], strict=False):
        mean, low, high, better, equal, worse = paired_gain(rankings, labels, before, after)
        print(
            f"  {after} : {mean:+.2f} [{low:+.2f} ; {high:+.2f}], "
            f"{better} demandes meilleures, {equal} égales, {worse} moins bonnes"
        )
    cal = calibration(found.rerank, found.best, labels)
    if cal.rows:
        print(f"\nSeuil de confiance (re-ranking), actuellement {CONFIDENCE} :")
        if cal.answered_floor:
            s, config, q = cal.answered_floor
            print(f"  meilleure offre d'une recherche qui en a de pertinentes : {s:.2f} au moins")
            print(f"    (le plus bas : « {config} », recherche {q})")
        if cal.empty_ceiling:
            s, config, q = cal.empty_ceiling
            print(f"  meilleure offre d'une recherche sans offre pertinente : {s:.2f} au plus")
            print(f"    (« {config} », recherche {q})")
        if cal.lowest_relevant is not None:
            print(
                f"  offre pertinente la moins bien notée, à tout rang : {cal.lowest_relevant:.2f}"
            )
        print("  seuil  précision  rappel  offres gardées")
        for t, precision, recall, kept in cal.rows:
            print(f"  {t:5.2f}  {precision:9.2f}  {recall:6.2f}  {kept:14}")
    if unjudged:
        print(
            f"\n{len(unjudged)} offres du top 10 ne sont pas jugées : relancer « radar eval pool »."
        )


LEVELS = {"required": "exigé", "nice_to_have": "un plus"}


def _offer_and_profile(args):
    """The stored offer, its text for Claude, and the profile; or exit with the reason."""
    from pathlib import Path

    from .fit import offer_text
    from .sources.careers.fetch import PoliteFetcher

    if not args.profile or not Path(args.profile).exists():
        sys.exit("Il faut ton profil (ton CV en texte) dans data/profile.md, ou --profile.")
    profile = Path(args.profile).read_text(encoding="utf-8")
    conn = _connect()
    offer = db.get_offer(conn, args.offer)
    if offer is None:
        sys.exit(f"Offre introuvable : {args.offer} (numéro affiché par « radar search »).")
    if offer.source != "france_travail" and not PoliteFetcher().allows_ai_input(offer.url):
        sys.exit("Ce site demande que ses pages ne servent pas d'entrée à une IA : pas d'analyse.")
    text = offer_text(
        offer.title, offer.company, offer.city, offer.kinds, offer.weekly_hours, offer.description
    )
    return conn, offer, text, profile


def cmd_fit(args) -> None:
    from .fit import fit_offer

    conn, offer, _, profile = _offer_and_profile(args)
    fit, _ = fit_offer(conn, offer, profile, again=args.again)

    print(f"{offer.title} — {offer.company or '?'} — {offer.city}  (#{offer.id})")
    print(f"{offer.url}\n")
    print(fit.summary + "\n")
    groups = (
        ("covered", "Ce que tu as déjà", "✓"),
        ("to_confirm", "À confirmer : ajoute-le à ton CV seulement si c'est vrai", "?"),
        ("missing", "Ce qui te manque", "✗"),
    )
    for status, heading, mark in groups:
        items = [r for r in fit.requirements if r.status == status]
        if not items:
            continue
        print(f"{heading} ({len(items)})")
        for r in items:
            quote = f"« {r.evidence} »" + ("" if r.evidence_found else " (citation non retrouvée)")
            print(f"  {mark} {r.skill} [{LEVELS[r.level]}] — offre : {quote}")
            if r.profile_evidence:
                print(f"      ton profil : « {r.profile_evidence} »")
            if r.suggestion:
                print(f"      si c'est vrai, ajoute : « {r.suggestion} »")
            if r.note:
                print(f"      {r.note}")
        print()
    for i, p in enumerate(fit.projects, 1):
        print(f"Mini-projet {i} — {p.skill} : {p.title} ({p.duration})")
        print(f"  {p.goal}")
        for step in p.steps:
            print(f"   - {step}")
        print(f"  Ce que ça montre : {p.shows}\n")


def cmd_draft(args) -> None:
    from .draft import write

    _, offer, text, profile = _offer_and_profile(args)
    if offer.closed:
        sys.exit("Cette offre n'est plus en ligne.")
    draft = write(text, offer.contact, profile)
    print("Brouillon à relire, modifier et envoyer toi-même : rien n'est envoyé.\n")
    print(f"Offre : {offer.title} — {offer.company or '?'} (#{offer.id})")
    if offer.contact:
        print(f"Contact publié dans l'offre : {offer.contact}")
    print(f"Lien de l'offre : {offer.url}\n")
    print(f"Objet : {draft.subject}\n")
    print(draft.body + "\n")
    print("Ce que le message dit de toi :")
    for fact in draft.facts:
        if fact.found:
            print(f"  ✓ {fact.claim} — ton profil : « {fact.profile_quote} »")
        else:
            print(f"  ⚠ {fact.claim} — introuvable dans ton profil : vérifie avant d'envoyer")


def cmd_web(args) -> None:
    import uvicorn

    from .web import create_app

    if args.host not in ("127.0.0.1", "localhost"):
        print(
            "Attention : le suivi des candidatures et ton profil seront visibles depuis le réseau."
        )
    print(f"Job Radar : http://{args.host}:{args.port}  (Ctrl+C pour arrêter)")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


def cmd_mcp(args) -> None:
    from .mcp_server import build

    build().run("stdio")  # nothing may be printed here: stdout carries the protocol


def cmd_agent(args) -> None:
    import asyncio

    import httpx

    from .agent import run
    from .mcp_server import APP, build

    def show(step) -> None:
        arguments = ", ".join(f"{k}={v!r}" for k, v in step.arguments.items())
        print(f"  {'✗' if step.error else '→'} {step.tool}({arguments})", flush=True)

    def free_card() -> None:
        # A 4 GB card shared with the re-ranker made each turn of the model 2 to 3 times slower.
        with contextlib.suppress(httpx.HTTPError):  # app not started: the tools will say so
            httpx.post(f"{APP}/api/card/free", timeout=30)

    answer = asyncio.run(
        run(args.question, build(), args.model, on_step=show, before_model=free_card)
    )
    print(f"\n{answer.text}")
    if answer.unknown_offers:
        numbers = ", ".join(f"#{n}" for n in answer.unknown_offers)
        print(f"\n⚠ Offres citées qu'aucun outil n'a renvoyées : {numbers}")


def cmd_eval_agent(args) -> None:
    """Tool choice: the first call the model makes, against the one written by hand."""
    import asyncio
    import json
    import time
    from pathlib import Path

    from mcp import Client

    from .agent import SYSTEM, ask_model, ollama_tools, right_call
    from .mcp_server import build

    async def published():
        async with Client(build()) as client:
            return ollama_tools((await client.list_tools()).tools)

    tools = asyncio.run(published())
    cases = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    right, seconds = 0, []
    for case in cases:
        messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": case["question"]},
        ]
        started = time.perf_counter()
        message = ask_model(args.model, messages, tools, keep_alive="60s")
        seconds.append(time.perf_counter() - started)
        ok = right_call(message, case["expected"])
        right += ok
        calls = [c["function"] for c in message.get("tool_calls") or []]
        made = "; ".join(f"{c['name']}({c['arguments']})" for c in calls) or "aucun outil"
        print(f"{'✓' if ok else '✗'} {case['question']}\n    {made}", flush=True)
    print(f"\nBon premier appel : {right}/{len(cases)} ({right / len(cases):.0%})")
    print(f"Temps médian : {sorted(seconds)[len(seconds) // 2]:.1f} s")


def cmd_eval_agent_runs(args) -> None:
    """Whole questions, on an app with fixed answers: were the right tools used, and no other?"""
    import asyncio
    import json
    import time
    from functools import partial
    from pathlib import Path

    import httpx

    from .agent import ask_model, run
    from .mcp_server import build

    loaded = partial(ask_model, keep_alive="60s")
    reference = json.loads(Path(args.reference).read_text(encoding="utf-8"))

    def answer(request: httpx.Request) -> httpx.Response:
        found = reference["app"].get(request.url.path)
        if found is None:
            return httpx.Response(404, json={"detail": "introuvable"})
        return httpx.Response(200, json=found)

    http = httpx.Client(base_url="http://app", transport=httpx.MockTransport(answer))
    right, invented, seconds = 0, 0, []
    for case in reference["runs"] * args.repeat:  # the card's rounding changes some answers
        started = time.perf_counter()
        result = asyncio.run(run(case["question"], build(http), args.model, chat=loaded))
        seconds.append(time.perf_counter() - started)
        used = [s.tool for s in result.steps if not s.error]
        ok = sorted(used) == sorted(case["tools"])
        right += ok
        invented += bool(result.unknown_offers)
        print(f"{'✓' if ok else '✗'} {case['question']}\n    {', '.join(used) or 'aucun outil'}")
        if args.show:
            print(f"    {result.text}\n")
    count = len(seconds)
    print(f"\nBons outils, et seulement eux : {right}/{count} ({right / count:.0%})")
    print(f"Réponses citant une offre inconnue : {invented}/{count}")
    print(f"Temps médian : {sorted(seconds)[count // 2]:.1f} s")


def cmd_eval_fit(args) -> None:
    """Generation: the skills the model reads in offers, against a list written by hand."""
    import json
    import time
    from pathlib import Path

    from .evaluate import score_fit
    from .fit import DEFAULT_MODEL, analyse, offer_text

    profile = Path(args.profile).read_text(encoding="utf-8")
    conn = _connect()
    scores, seconds = [], []
    for key, expected in json.loads(Path(args.reference).read_text(encoding="utf-8")).items():
        source, source_id = key.split(" ")
        row = conn.execute(
            "SELECT title, company_name, city, description FROM offers"
            " WHERE source = %s AND source_id = %s",
            (source, source_id),
        ).fetchone()
        if row is None:
            print(f"{expected['title']} : offre absente de la base")
            continue
        text = offer_text(row[0], row[1], row[2], ["apprenticeship"], None, row[3])
        started = time.perf_counter()
        fit = analyse(text, profile, model=args.model or DEFAULT_MODEL)
        seconds.append(time.perf_counter() - started)
        one = score_fit(fit.requirements, expected["must"], expected["also"])
        scores.append(one)
        print(
            f"{expected['title']} : {one.found}/{one.expected} trouvées, "
            f"{one.right}/{one.given} justes, {seconds[-1]:.0f} s",
            flush=True,
        )
        if args.show:
            print("   " + ", ".join(f"{r.skill} [{r.status}]" for r in fit.requirements))
    if not scores:
        sys.exit("Aucune offre de la référence n'est dans la base.")

    def share(top: str, bottom: str) -> str:
        total = sum(getattr(s, bottom) for s in scores)
        value = sum(getattr(s, top) for s in scores)
        return f"{value}/{total} ({value / total:.0%})" if total else "–"

    print(f"\nExigences retrouvées : {share('found', 'expected')}")
    print(f"Exigences justes : {share('right', 'given')}")
    print(f"Répétées : {share('repeated', 'given')}")
    print(f"« Acquis » que l'offre ne demande pas : {share('false_covered', 'covered')}")
    print(f"Temps médian : {sorted(seconds)[len(seconds) // 2]:.0f} s")


def cmd_eval_page(args) -> None:
    import json
    from pathlib import Path

    from .judge_page import page

    sheets = [json.loads(f.read_text("utf-8")) for f in sorted(Path(args.sheets).glob("*.json"))]
    if not sheets:
        sys.exit(f"Aucune fiche dans {args.sheets} : lancer d'abord « radar eval pool ».")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(sheets), "utf-8")
    count = sum(len(s["items"]) for s in sheets)
    print(f"{count} offres à juger dans {out.resolve()} : ouvre-la dans ton navigateur.")


def cmd_eval_import(args) -> None:
    import json
    from collections import Counter
    from pathlib import Path

    from .evaluate import import_labels

    out = Path(args.out)
    # Merged into the judgments already made: a new evaluation set adds to the old ones.
    labels = json.loads(out.read_text("utf-8")) if out.exists() else {}
    labels = dict(sorted((labels | import_labels(Path(args.directory))).items()))
    out.write_text(json.dumps(labels, ensure_ascii=False, indent=1) + "\n", "utf-8")
    counts = Counter((v["by"], v["label"]) for v in labels.values())
    print(f"{len(labels)} jugements écrits dans {args.out} :")
    for (by, label), n in sorted(counts.items()):
        print(f"  {by:8} {label:6} {n}")


def cmd_offers(args) -> None:
    town = _town(args.town)
    kinds = [Kind(k) for k in args.kind] if args.kind else None
    rows = db.offers_within(_connect(), town.latitude, town.longitude, args.radius, kinds)
    print(f"{len(rows)} offres à moins de {args.radius} km de {town.name}.\n")
    for o in rows:
        approx = "≈" if o.precision == "town" else " "
        what = ", ".join(KIND_LABELS[k] for k in o.kinds) + _hours(o.weekly_hours)
        print(f"{approx}{o.distance_km:5.1f} km  [{what}] {o.title[:60]}")
        print(f"{'':10}#{o.id} — {o.company or '?'} — {o.city} — {o.url}")
        if o.contact:
            print(f"{'':10}contact publié : {o.contact[:120]}")


def main(argv: list[str] | None = None) -> None:
    # Trust the certificates of the operating system, not only Python's bundle: an antivirus
    # that inspects HTTPS (Avast, Kaspersky…) signs sites with its own root, which only the
    # system store knows.
    truststore.inject_into_ssl()
    load_dotenv()
    telemetry.setup("job-radar")
    parser = argparse.ArgumentParser(prog="radar", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("companies", help="les employeurs autour d'une commune")
    p.add_argument("--town", required=True)
    p.add_argument("--radius", type=float, default=10, help="en km (50 au plus)")
    p.add_argument(
        "--sections", help="sections d'activité INSEE, ex. J (information-communication)"
    )
    p.add_argument("--naf", help="préfixes de code NAF à afficher, ex. 62,63")
    p.add_argument("--max", type=int, default=300, help="nombre d'entreprises à lire au plus")
    p.set_defaults(func=cmd_companies)

    p = sub.add_parser("careers", help="lit les offres du site carrières d'une entreprise")
    p.add_argument("url")
    p.add_argument("--max-pages", type=int, default=50)
    p.set_defaults(func=cmd_careers)

    p = sub.add_parser("feed", help="lit le flux public d'un logiciel de recrutement")
    p.add_argument("provider", choices=["greenhouse", "lever", "recruitee"])
    p.add_argument("identifier")
    p.add_argument("--region", default="", choices=["", "eu"])
    p.set_defaults(func=cmd_feed)

    p = sub.add_parser("francetravail", help="les offres France Travail autour d'une commune")
    p.add_argument("--town")
    p.add_argument(
        "--refresh", action="store_true", help="relit les offres connues (heures, retraits)"
    )
    p.add_argument("--france", action="store_true", help="toute la France, par département")
    p.add_argument("--radius", type=float, default=20)
    p.add_argument("--kind", nargs="+", choices=[k.value for k in Kind])
    p.add_argument("--keywords", default="", help="mots-clés, ex. data")
    p.add_argument("--max", type=int, default=1000, help="offres au plus par type")
    p.set_defaults(func=cmd_francetravail)

    p = sub.add_parser(
        "lba", help="les offres d'alternance de La bonne alternance (toute la France)"
    )
    p.add_argument("--file", help="un export déjà téléchargé, au lieu de le télécharger")
    p.add_argument(
        "--field",
        default="informatique",
        choices=list(ROME_FIELDS),
        help="domaine des entreprises sans offre gardées pour la carte",
    )
    p.set_defaults(func=cmd_lba)

    p = sub.add_parser("hiring", help="les entreprises qui recrutent, même sans offre publiée")
    p.add_argument("--town", required=True)
    p.add_argument("--radius", type=float, default=30)
    p.add_argument(
        "--field",
        default="data",
        help=f"domaine ({', '.join(ROME_FIELDS)}) ou codes ROME séparés par des virgules",
    )
    p.set_defaults(func=cmd_hiring)

    sub.add_parser(
        "index", help="calcule les vecteurs des offres nouvelles ou modifiées"
    ).set_defaults(func=cmd_index)

    p = sub.add_parser("explain", help="une recherche pas à pas : ce que produit chaque étape")
    p.add_argument("request", help='ex. "alternance data analyst"')
    p.add_argument("--town", default="Mulhouse", help="d'où se mesurent les distances")
    p.add_argument("--radius", type=float, help="en km (sans rayon : toute la France)")
    p.add_argument("--fit", action="store_true", help="ajoute la génération sur l'offre n° 1")
    p.add_argument("--rewrite", action="store_true", help="fait reformuler la demande d'abord")
    p.add_argument(
        "--profile", default="data/profile.md" if os.path.exists("data/profile.md") else None
    )
    p.add_argument("--out", help="écrit aussi la trace dans ce fichier Markdown")
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("search", help="recherche les offres qui correspondent à une demande")
    p.add_argument("request", help='ex. "alternance data"')
    p.add_argument("--town", help="commune (sinon celle nommée dans la demande)")
    p.add_argument("--radius", type=float, help="en km (défaut 30)")
    p.add_argument("--kind", nargs="+", choices=[k.value for k in Kind])
    p.add_argument(
        "--profile", default="data/profile.md" if os.path.exists("data/profile.md") else None
    )
    p.add_argument("--mode", choices=["hybrid", "vector", "fulltext"], default="hybrid")
    p.add_argument(
        "--rewrite",
        action="store_true",
        help="fait reformuler la demande par le modèle de langage (aidait avec Claude, pas avec "
        "un petit modèle local : voir eval/)",
    )
    p.add_argument("--no-rerank", dest="rerank", action="store_false")
    p.add_argument("-n", type=int, default=15, help="nombre de résultats")
    p.set_defaults(func=cmd_search)

    ev = sub.add_parser("eval", help="mesure la qualité de la recherche").add_subparsers(
        dest="eval_command", required=True
    )
    for name, func, help_ in (
        ("pool", cmd_eval_pool, "réunit les offres à juger"),
        ("score", cmd_eval_score, "calcule nDCG, MRR, précision et rappel par configuration"),
    ):
        p = ev.add_parser(name, help=help_)
        p.add_argument("--queries", default="eval/queries.json")
        p.add_argument("--rewrites", default="eval/rewrites.json")
        p.add_argument(
            "--llm",
            nargs="+",
            default=[llm.MODEL],
            help="modèles comparés pour la réécriture, ex. ollama:qwen3.5:2b ollama:qwen3.5:4b",
        )
        p.add_argument(
            "--profile", default="data/profile.md" if os.path.exists("data/profile.md") else None
        )
        p.set_defaults(func=func)
        if name == "pool":
            p.add_argument("--depth", type=int, default=10)
            p.add_argument("--out", default="eval/pool.json")
            p.add_argument("--sheets", default="eval/sheets", help="fiches à juger, en aveugle")
        else:
            p.add_argument("--labels", default="eval/labels.json")
        p.add_argument(
            "--as-of",
            type=datetime.fromisoformat,
            help="les offres en ligne à cette date (celle des jugements)",
        )

    p = ev.add_parser("page", help="la page de jugement à l'aveugle, à ouvrir dans le navigateur")
    p.add_argument("--sheets", default="eval/sheets")
    p.add_argument("--out", default="data/judge.html")
    p.set_defaults(func=cmd_eval_page)

    p = ev.add_parser("import", help="reprend les jugements exportés de la page d'étiquetage")
    p.add_argument(
        "directory", help="le fichier exporté par la page, ou un dossier d'un JSON par offre"
    )
    p.add_argument("--out", default="eval/labels.json")
    p.set_defaults(func=cmd_eval_import)

    p = ev.add_parser("fit", help="mesure la génération : les exigences lues dans les offres")
    p.add_argument("--reference", default="eval/requirements.json")
    p.add_argument("--profile", default="data/profile.md")
    p.add_argument("--model", help="par défaut : RADAR_LLM")
    p.add_argument("--show", action="store_true", help="affiche les compétences trouvées")
    p.set_defaults(func=cmd_eval_fit)

    p = ev.add_parser("agent", help="mesure l'agent : le premier outil appelé, et ses arguments")
    p.add_argument("--reference", default="eval/agent.json")
    p.add_argument("--model", default=os.environ.get("RADAR_AGENT_LLM", "ollama:qwen3.5:4b"))
    p.set_defaults(func=cmd_eval_agent)

    p = ev.add_parser("agent-runs", help="mesure l'agent sur des questions entières")
    p.add_argument("--reference", default="eval/agent-runs.json")
    p.add_argument("--model", default=os.environ.get("RADAR_AGENT_LLM", "ollama:qwen3.5:4b"))
    p.add_argument("--show", action="store_true", help="affiche les réponses")
    p.add_argument("--repeat", type=int, default=1, help="pose chaque question plusieurs fois")
    p.set_defaults(func=cmd_eval_agent_runs)

    p = sub.add_parser(
        "fit", help="ton profil face à une offre : acquis, à confirmer, manques, mini-projets"
    )
    p.add_argument("offer", help="numéro de l'offre (#1234, affiché par radar search) ou URL")
    p.add_argument(
        "--profile", default="data/profile.md" if os.path.exists("data/profile.md") else None
    )
    p.add_argument("--again", action="store_true", help="refait l'analyse au lieu du cache")
    p.set_defaults(func=cmd_fit)

    p = sub.add_parser("draft", help="un brouillon de message au recruteur, à envoyer toi-même")
    p.add_argument("offer", help="numéro de l'offre (#1234) ou URL")
    p.add_argument(
        "--profile", default="data/profile.md" if os.path.exists("data/profile.md") else None
    )
    p.set_defaults(func=cmd_draft)

    p = sub.add_parser("web", help="le radar dans le navigateur : carte, recherche, suivi")
    p.add_argument("--host", default="127.0.0.1", help="127.0.0.1 : sur cet ordinateur seulement")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_web)

    sub.add_parser(
        "mcp", help="serveur MCP : le radar comme outils pour un assistant IA (lecture seule)"
    ).set_defaults(func=cmd_mcp)

    p = sub.add_parser("agent", help="pose une question : un modèle local utilise le radar")
    p.add_argument("question", help='ex. "3 alternances data à Lyon, et laquelle me va ?"')
    p.add_argument("--model", default=os.environ.get("RADAR_AGENT_LLM", "ollama:qwen3.5:4b"))
    p.set_defaults(func=cmd_agent)

    p = sub.add_parser("offers", help="le radar : les offres autour d'une commune")
    p.add_argument("--town", required=True)
    p.add_argument("--radius", type=float, default=20)
    p.add_argument("--kind", nargs="+", choices=[k.value for k in Kind])
    p.set_defaults(func=cmd_offers)

    args = parser.parse_args(argv)
    args.func(args)
