"""The public demo: the real search on fictional data, without anything private.

Offers, companies and the CV are invented (offers.json, profile.md): the terms of the real
sources do not allow anyone to republish their offers freely, and the student's own CV and
applications stay on the student's computer. The analyses (fits.json) are real answers of the
local model on this fictional data, computed beforehand: the demo has no graphics card.

    DATABASE_URL=... python -m job_radar.demo load     # once, when the image is built
    DATABASE_URL=... python -m job_radar.demo serve
    RADAR_LLM=ollama:... python -m job_radar.demo analyse   # rewrites fits.json
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

from .. import db
from ..models import Kind, Location, Offer

SOURCE = "demo"
HERE = Path(__file__).parent
PROFILE = HERE / "profile.md"
FITS = HERE / "fits.json"
ANALYSED = ("data", "ia générative", "machine learning", "intelligence artificielle")

# Days since the application was sent, then since the company answered.
APPLICATIONS = [
    ("Data analyst", "interview", 12, 3),
    ("Data engineer", "sent", 9, None),
    ("Développeur IA générative", "followed_up", 16, None),
    ("Machine learning engineer", "rejected", 21, 10),
    ("Data scientist", "to_apply", None, None),
]


def offers() -> list[Offer]:
    return [
        Offer(
            source=SOURCE,
            source_id=o["id"],
            url=f"https://example.com/{o['id']}",  # a domain reserved for examples
            title=o["title"],
            company=o["company"],
            description=o["description"],
            kinds=frozenset(Kind(k) for k in o["kinds"]),
            location=Location(
                city=o["city"], latitude=o["lat"], longitude=o["lon"], precision="town"
            ),
            weekly_hours=o["weekly_hours"],
        )
        for o in json.loads((HERE / "offers.json").read_text(encoding="utf-8"))
    ]


def require_demo_database(conn) -> None:
    """Never load into, nor serve, a database holding anything else than the demo."""
    (exists,) = conn.execute("SELECT to_regclass('offers') IS NOT NULL").fetchone()
    if not exists:
        return
    (real,) = conn.execute(
        "SELECT (SELECT count(*) FROM offers WHERE source <> %s)"
        " + (SELECT count(*) FROM applications a LEFT JOIN offers o ON o.id = a.offer_id"
        "    WHERE o.source IS DISTINCT FROM %s)",
        (SOURCE, SOURCE),
    ).fetchone()
    if real:
        raise SystemExit("Cette base contient autre chose que la démo : je n'y touche pas.")


def load(conn, embedder) -> None:
    from ..embed import offer_text
    from ..fit import Fit, fit_offer

    require_demo_database(conn)
    db.init_schema(conn)
    db.upsert_offers(conn, offers())
    db.mark_schools(conn)
    todo = db.offers_to_embed(conn)
    vectors = embedder.passages([offer_text(t, c, city, k, d) for _, t, c, city, k, d in todo])
    db.set_embeddings(conn, [(row[0], v) for row, v in zip(todo, vectors, strict=True)])
    profile = PROFILE.read_text(encoding="utf-8")
    for key, stored in json.loads(FITS.read_text(encoding="utf-8")).items():
        source_id, lang = key.split("|")
        offer = db.get_offer(conn, f"https://example.com/{source_id}")
        fit_offer(conn, offer, profile, lambda *_, s=stored, **__: Fit(**s), lang=lang)


def reset_applications(conn) -> None:
    """The example tracker, dated from today."""
    require_demo_database(conn)
    today = date.today()
    with conn.transaction():
        conn.execute("DELETE FROM applications")
        for job, status, sent, answered in APPLICATIONS:
            (offer_id,) = conn.execute(
                "SELECT id FROM offers WHERE title = %s ORDER BY source_id LIMIT 1",
                (f"Alternance {job} (H/F)",),
            ).fetchone()
            values = {"offer_id": offer_id, "status": status}
            if sent is not None:
                values["applied_on"] = today - timedelta(days=sent)
            if answered is not None:
                values["answered_on"] = today - timedelta(days=answered)
            db.add_application(conn, **values)


def services(database_url: str, **replaced):
    from ..web import Services

    def not_here(*_, **__):
        raise RuntimeError("no language model in the demo")

    return Services(
        **{
            "database_url": database_url,
            "profile_path": PROFILE,
            "rewrite": None,
            "analyse": not_here,
            "draft": not_here,
            "allows_ai_input": lambda url: True,
            "top_k": 20,  # two shared processors re-rank 20 offers, not 50
            "demo": True,
        }
        | replaced
    )


def analyse() -> None:
    """Real answers of the local model, kept with the demo. Resumes where it stopped."""
    from ..fit import analyse as ask
    from ..fit import offer_text

    done = json.loads(FITS.read_text(encoding="utf-8")) if FITS.exists() else {}
    profile = PROFILE.read_text(encoding="utf-8")
    for o in offers():
        if o.company.startswith("École") or not any(w in o.title.lower() for w in ANALYSED):
            continue
        for lang in ("fr", "en"):
            key = f"{o.source_id}|{lang}"
            if key in done:
                continue
            kinds = sorted(k.value for k in o.kinds)
            text = offer_text(
                o.title, o.company, o.location.city, kinds, o.weekly_hours, o.description
            )
            done[key] = ask(text, profile, lang=lang).model_dump()
            FITS.write_text(
                json.dumps(done, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            print(key, o.title, flush=True)


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "analyse":
        return analyse()
    if command not in ("load", "serve"):
        raise SystemExit(__doc__)
    url = os.environ["DATABASE_URL"]  # no default: the default is the student's own database
    with db.connect(url) as conn:
        if command == "load":
            from ..embed import Embedder

            return load(conn, Embedder())
        reset_applications(conn)

    import uvicorn

    from ..web import create_app

    uvicorn.run(
        create_app(services(url)),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "7860")),
        log_level="warning",
        limit_concurrency=60,
    )
