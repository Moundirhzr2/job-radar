"""The public demo: fictional data only, and nothing a visitor can change."""

import json

import pytest
from fastapi.testclient import TestClient

from job_radar import db, demo
from job_radar.fit import Fit, check, offer_text
from job_radar.models import Offer
from job_radar.web import create_app
from tests.conftest import TEST_DATABASE_URL
from tests.test_pipeline import FakeReranker
from tests.test_search import axis


class Embedder:
    def passages(self, texts):
        return [axis(i) for i, _ in enumerate(texts)]

    def query(self, text):
        return axis(0)


@pytest.fixture
def web(conn):
    demo.load(conn, Embedder())
    demo.reset_applications(conn)
    services = demo.services(TEST_DATABASE_URL, embedder=Embedder, reranker=FakeReranker)
    with TestClient(create_app(services)) as client:
        yield client


def test_a_visitor_reads_everything_and_changes_nothing(web):
    assert "<body data-demo " in web.get("/").text
    tracker = web.get("/api/applications").json()["applications"]
    assert len(tracker) == len(demo.APPLICATIONS)
    for call in (
        web.post("/api/applications", json={"company": "x"}),
        web.patch(f"/api/applications/{tracker[0]['id']}", json={"notes": "x"}),
        web.delete(f"/api/applications/{tracker[0]['id']}"),
        web.post(f"/api/offers/{tracker[0]['offer_id']}/draft"),
        web.post("/api/card/free"),
    ):
        assert call.status_code == 403 and call.json()["detail"]["code"] == "demo_read_only"
    assert web.get("/api/applications").json()["applications"] == tracker


def test_search_and_prepared_analyses(web, conn):
    params = {"q": "data analyst", "lat": 48.85, "lon": 2.35}
    found = web.get("/api/search", params=params).json()
    assert found["results"] and found["results"][0]["source"] == "demo"
    ids = dict(conn.execute("SELECT source_id, id FROM offers").fetchall())
    # `again` would start a new analysis: the demo answers with the stored one
    fit = web.post(f"/api/offers/{ids['demo-001']}/fit?again=true")
    assert fit.status_code == 200 and fit.json()["cached"] and fit.json()["requirements"]
    none = web.post(f"/api/offers/{ids['demo-060']}/fit")
    assert none.status_code == 404 and none.json()["detail"]["code"] == "demo_no_fit"


def test_stored_analyses_quote_the_current_texts():
    offers = {o.source_id: o for o in demo.offers()}
    profile = demo.PROFILE.read_text(encoding="utf-8")
    stored = json.loads(demo.FITS.read_text(encoding="utf-8"))
    assert stored
    for key, fit in stored.items():
        o = offers[key.split("|")[0]]
        kinds = sorted(k.value for k in o.kinds)
        text = offer_text(o.title, o.company, o.location.city, kinds, None, o.description)
        checked = check(Fit(**fit), text, profile)
        assert any(r.evidence_found for r in checked.requirements), key


def test_the_demo_refuses_a_real_database(conn):
    db.upsert_offers(conn, [Offer("france_travail", "1", "https://example.org/1", "Réelle")])
    for action in (lambda: demo.load(conn, Embedder()), lambda: demo.reset_applications(conn)):
        with pytest.raises(SystemExit):
            action()
    conn.execute("DELETE FROM offers")
    db.add_application(conn, company="Candidature personnelle")
    with pytest.raises(SystemExit):
        demo.reset_applications(conn)
    assert len(db.list_applications(conn)) == 1
