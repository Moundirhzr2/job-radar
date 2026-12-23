"""The web API, on a real PostgreSQL, with fake models and a fake Claude (no network, no key)."""

import json

import pytest
from fastapi.testclient import TestClient

from job_radar import db
from job_radar.draft import Draft
from job_radar.draft import check as check_draft
from job_radar.fit import Fit, check
from job_radar.models import Kind, Location, Offer
from job_radar.rewrite import RewrittenQuery
from job_radar.sources.geo import GeocodingUnavailable, Town
from job_radar.web import Services, create_app
from tests.conftest import TEST_DATABASE_URL
from tests.test_draft import ANSWER as DRAFT
from tests.test_fit import ANSWER as FIT
from tests.test_fit import PROFILE
from tests.test_pipeline import FakeEmbedder, FakeReranker
from tests.test_search import MULHOUSE, indexed  # noqa: F401  (indexed is a fixture)


class FakeGeocoder:
    def search(self, name, limit=5):
        if name == "panne":
            raise GeocodingUnavailable("down")
        return [Town("Mulhouse", "68224", ("68100", "68200"), *MULHOUSE, 105000)][:limit]


def fake_fit(text, profile):
    return check(Fit(**json.loads(json.dumps(FIT))), text, profile)


@pytest.fixture
def web(indexed, tmp_path):  # noqa: F811
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE, encoding="utf-8")
    calls = []
    services = Services(
        database_url=TEST_DATABASE_URL,
        profile_path=profile,
        geocoder=FakeGeocoder(),
        embedder=FakeEmbedder,
        reranker=FakeReranker,
        rewrite=None,
        analyse=lambda text, prof, lang="fr", on_partial=None: (
            calls.append(f"fit-{lang}") or fake_fit(text, prof)
        ),
        draft=lambda text, contact, prof: check_draft(Draft(**DRAFT), prof),
        allows_ai_input=lambda url: True,
    )
    with TestClient(create_app(services)) as client:
        client.calls, client.services = calls, services
        yield client


def ids_by_title(client, titles):
    radar = client.get(
        "/api/radar", params={"lat": MULHOUSE[0], "lon": MULHOUSE[1], "radius_km": 150}
    )
    return {o["title"]: o["id"] for o in radar.json()["offers"] if o["title"] in titles}


def test_page_and_towns(web):
    assert "Job Radar" in web.get("/").text
    script = web.get("/static/app.js")
    assert script.status_code == 200 and "javascript" in script.headers["content-type"]
    assert web.get("/static/style.css").status_code == 200
    towns = web.get("/api/towns", params={"q": "Mulhouse"}).json()
    assert towns[0] | {} == {
        "name": "Mulhouse", "insee": "68224", "postal_codes": ["68100", "68200"],
        "lat": MULHOUSE[0], "lon": MULHOUSE[1],
    }  # fmt: skip
    down = web.get("/api/towns", params={"q": "panne"})
    assert down.status_code == 503 and down.json()["detail"]["code"] == "geocoding_unavailable"
    assert web.get("/api/towns", params={"q": "x"}).status_code == 422  # too short


def test_radar_offers_and_places(web):
    params = {"lat": MULHOUSE[0], "lon": MULHOUSE[1], "radius_km": 30}
    radar = web.get("/api/radar", params=params).json()
    assert radar["count"] == len(radar["offers"]) == 3  # Strasbourg is outside 30 km
    distances = [o["distance_km"] for o in radar["offers"]]
    assert distances == sorted(distances)
    assert all(o["lat"] and o["lon"] for o in radar["offers"])
    assert sum(p["count"] for p in radar["places"]) == 3
    only = web.get("/api/radar", params=params | {"kind": "apprenticeship"}).json()
    assert [o["title"] for o in only["offers"]] == ["Alternance Développeur Python"]
    assert web.get("/api/radar", params=params | {"radius_km": 500}).status_code == 422


def test_search_without_rewriting_and_with_a_failing_rewrite(web):
    params = {"q": "data sql", "lat": MULHOUSE[0], "lon": MULHOUSE[1], "radius_km": 30}
    found = web.get("/api/search", params=params | {"rewrite": "false"}).json()
    assert found["results"][0]["title"] == "Data analyst (H/F)"
    assert found["results"][0]["score"] == 1.0 and found["confident"]
    assert found["query"]["rewritten"] is False and found["notice"] is None
    assert found["results"][0]["source"] == "test"

    def broken(request, profile):
        raise RuntimeError("no key")

    web.services.rewrite = broken
    found = web.get("/api/search", params=params).json()
    assert found["notice"] == {"code": "rewrite_unavailable", "error": "RuntimeError"}
    assert found["results"]


def test_a_request_is_rewritten_once_whatever_the_radius(web):
    asked = []

    def rewrite(request, profile):
        asked.append(request)
        return RewrittenQuery(
            semantic_query="offre data", keywords=["data"], kinds=[], town=None, radius_km=None
        )

    web.services.rewrite = rewrite
    params = {"q": "data sql", "lat": MULHOUSE[0], "lon": MULHOUSE[1]}
    for radius in (10, 30):
        found = web.get("/api/search", params=params | {"radius_km": radius}).json()
        assert found["query"]["rewritten"] is True
    web.get("/api/search", params=params | {"q": "Data  SQL"})  # same request, other spacing
    assert asked == ["data sql"]


def test_offer_detail_fit_cache_and_draft(web):
    offer_id = ids_by_title(web, {"Data analyst (H/F)"})["Data analyst (H/F)"]
    detail = web.get(f"/api/offers/{offer_id}").json()
    assert detail["title"] == "Data analyst (H/F)" and detail["application_id"] is None
    missing = web.get("/api/offers/999999")
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "offer_not_found"

    first = web.post(f"/api/offers/{offer_id}/fit").json()
    second = web.post(f"/api/offers/{offer_id}/fit").json()
    assert (first["cached"], second["cached"], web.calls) == (False, True, ["fit-fr"])
    by_skill = {r["skill"]: r for r in second["requirements"]}
    assert by_skill["dbt"]["status"] == "to_confirm" and by_skill["dbt"]["note"]
    assert by_skill["dbt"]["profile_evidence_found"] is False
    assert by_skill["SQL"]["profile_evidence_found"] is True

    english = web.post(f"/api/offers/{offer_id}/fit", params={"lang": "en"}).json()
    assert english["cached"] is False and web.calls == ["fit-fr", "fit-en"]  # its own cache
    assert web.post(f"/api/offers/{offer_id}/fit", params={"lang": "de"}).status_code == 422

    draft = web.post(f"/api/offers/{offer_id}/draft").json()
    assert draft["subject"] == DRAFT["subject"]
    assert [f["found"] for f in draft["facts"]] == [True, False]


def test_claude_is_never_asked_without_a_profile_or_against_a_site_refusal(web):
    offer_id = next(iter(ids_by_title(web, {"Cuisinier"}).values()))
    web.services.allows_ai_input = lambda url: False
    refused = web.post(f"/api/offers/{offer_id}/fit")
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "ai_input_refused"
    web.services.profile_path = None
    no_profile = web.post(f"/api/offers/{offer_id}/draft")
    assert no_profile.status_code == 409
    assert no_profile.json()["detail"]["code"] == "profile_missing"
    assert web.calls == []


def test_application_tracker(web):
    offer_id = next(iter(ids_by_title(web, {"Cuisinier"}).values()))
    tracked = web.post("/api/applications", json={"offer_id": offer_id}).json()
    assert tracked["title"] == "Cuisinier" and tracked["status"] == "to_apply"
    assert web.get(f"/api/offers/{offer_id}").json()["application_id"] == tracked["id"]

    spontaneous = web.post(
        "/api/applications", json={"company": "Boulangerie Martin", "channel": "sur place"}
    )
    assert spontaneous.status_code == 201
    nothing = web.post("/api/applications", json={"notes": "?"})
    assert nothing.status_code == 422 and nothing.json()["detail"]["code"] == "company_required"
    assert web.post("/api/applications", json={"company": "X", "status": "lost"}).status_code == 422

    sent = web.patch(f"/api/applications/{tracked['id']}", json={"status": "sent"}).json()
    assert sent["applied_on"] and sent["follow_up_on"] and not sent["follow_up_due"]
    web.patch(f"/api/applications/{tracked['id']}", json={"follow_up_on": "2026-01-01"})
    listing = web.get("/api/applications").json()
    assert listing["applications"][0]["follow_up_due"] is True  # past date: follow up now
    stats = listing["stats"]
    assert (stats["sent"], stats["answered"], stats["follow_ups_due"]) == (1, 0, 1)
    assert stats["by_status"]["to_apply"] == 1

    assert web.delete(f"/api/applications/{tracked['id']}").status_code == 204
    assert web.delete(f"/api/applications/{tracked['id']}").status_code == 404
    assert web.patch("/api/applications/999999", json={"notes": "x"}).status_code == 404


def test_towns_with_offers_whatever_the_spelling(web, conn):
    lat, lon = MULHOUSE
    db.upsert_offers(
        conn,
        [
            Offer(
                "test",
                f"t{i}",
                f"https://example.org/t{i}",
                "Serveur",
                kinds=frozenset({Kind.JOB}),
                location=Location(city=city, latitude=lat, longitude=lon, precision="town"),
            )
            for i, city in enumerate(["Mulhouse", "Mulhouse", "MULHOUSE"])
        ],
    )
    towns = web.get("/api/coverage").json()
    assert towns[0] == {
        "city": "Mulhouse", "count": 3, "lat": pytest.approx(lat), "lon": pytest.approx(lon)
    }  # fmt: skip


def test_employers_layers(web, conn):
    found = web.get(
        "/api/employers", params={"lat": MULHOUSE[0], "lon": MULHOUSE[1], "radius_km": 20}
    ).json()
    assert found == {"hiring": [], "digital": []}  # none loaded in this database
    assert db.list_applications(conn) == []


def test_the_web_api_returns_the_links(web):
    found = web.get(
        "/api/elsewhere",
        params={"q": "data", "town": "Mulhouse", "radius_km": 30, "kind": ["internship"]},
    )
    assert found.status_code == 200
    assert [link["site"] for link in found.json()] == [
        "LinkedIn",
        "Welcome to the Jungle",
        "HelloWork",
        "Indeed",
    ]
    assert "f_JT=I" in found.json()[0]["url"]
    assert web.get("/api/elsewhere", params={"q": "data", "town": ""}).status_code == 422


def test_without_a_radius_the_radar_and_the_search_cover_all_of_france(web):
    here = {"lat": MULHOUSE[0], "lon": MULHOUSE[1]}
    near = web.get("/api/radar", params=here | {"radius_km": 30}).json()["offers"]
    everywhere = web.get("/api/radar", params=here).json()
    assert len(everywhere["offers"]) > len(near) and not everywhere["capped"]
    assert any(o["distance_km"] > 30 for o in everywhere["offers"])  # Strasbourg
    found = web.get("/api/search", params=here | {"q": "developpeur python"}).json()
    assert any(r["distance_km"] > 30 for r in found["results"])


def test_density_draws_the_country_with_its_offers(web, conn):
    conn.execute("UPDATE offers SET city = 'Mulhouse' WHERE city = ''")
    found = web.get("/api/density").json()
    assert (
        found["total"]
        == conn.execute("SELECT count(*) FROM offers WHERE closed_at IS NULL").fetchone()[0]
    )
    assert sum(cell["count"] for cell in found["cells"]) <= found["total"]
    cell = max(found["cells"], key=lambda c: c["count"])
    assert cell["count"] > 0 and abs(cell["town"][0] - cell["lat"]) < 0.2


def test_the_reranker_leaves_the_card_for_the_local_model(monkeypatch):
    import time

    from job_radar import llm
    from job_radar.web.app import _lazy, card_for_the_llm

    built = []
    reranker = _lazy(lambda: built.append(1) or object())
    reranker()
    monkeypatch.setattr(llm, "MODEL", "claude-x")
    with card_for_the_llm(reranker):
        reranker()
    assert len(built) == 1  # Claude answers elsewhere: nothing to free
    monkeypatch.setattr(llm, "MODEL", "ollama:x")
    with card_for_the_llm(reranker):
        assert len(built) == 1
    for _ in range(50):
        if len(built) == 2:
            break
        time.sleep(0.02)
    assert len(built) == 2  # back for the next search
