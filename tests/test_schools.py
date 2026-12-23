"""Offers posted by a school for its own programme."""

import psycopg
import pytest
from psycopg import errors

from job_radar import db
from job_radar.models import Kind, Location, Offer
from job_radar.pipeline import CONFIDENCE, demote_schools
from job_radar.schools import copies, school_clue, title_key
from job_radar.search import Candidate


@pytest.mark.parametrize(
    "company, text",
    [
        ("ISCOD", "Vos missions : tableaux de bord."),
        (
            "",
            "Euridis Business School recrute, pour l'une de ses entreprises partenaires, un profil",
        ),
        ("REDSUP", "Nous recherchons pour notre entreprise partenaire un ingénieur"),
        ("Acme Sup", "Prépare ton MBA Manager d'Affaires en alternance avec nous !"),
    ],
)
def test_a_school_gives_itself_away(company, text):
    assert school_clue(company, text)


@pytest.mark.parametrize(
    "company, text",
    [
        ("VITALLIANCE", "De vraies perspectives grâce à notre centre de formation interne."),
        ("Mazars", "Étudiant au sein d'une école d'ingénieur, vous êtes à la recherche d'un stage"),
        ("École polytechnique", "La DSI de l'école recrute un développeur en alternance."),
        ("Thales", "En partenariat avec votre école, vous rejoindrez nos équipes data."),
    ],
)
def test_an_employer_that_mentions_a_school_is_not_one(company, text):
    assert school_clue(company, text) is None


def test_an_anonymous_copy_is_recognised_by_its_title():
    signed = ["Alternance DATA ANALYST CRM - Guyancourt (H/F)", "Développeur web (H/F)"]
    anonymous = {
        1: "Alternance Data Analyst CRM - Guyancourt (F/H)",
        2: "Alternance Data Analyst CRM - Lyon (F/H)",
        3: "Développeur web F/H",  # too common a title to prove anything
    }
    assert title_key(signed[0]) == "alternance data analyst crm guyancourt"
    assert list(copies(anonymous, signed)) == [1]


def candidate(i, score, school=None):
    return Candidate(i, f"Offre {i}", "", "", "u", ["job"], 1.0, "", i, None, 0.1,
                     school=school, extra={"rerank": score})  # fmt: skip


def test_a_school_offer_is_kept_but_never_an_answer():
    ranked = demote_schools([candidate(1, 0.99, "iscod"), candidate(2, 0.6), candidate(3, 0.1, "")])
    assert [c.id for c in ranked] == [2, 1, 3]
    assert ranked[1].extra["rerank"] < CONFIDENCE


def stored(source_id, company, title, description="Missions data."):
    return Offer(
        source="test", source_id=source_id, url=f"https://example.org/{source_id}", title=title,
        company=company, description=description, kinds=frozenset({Kind.APPRENTICESHIP}),
        location=Location(city="Mulhouse"),
    )  # fmt: skip


def test_marking_reads_each_version_of_an_offer_once(conn):
    school = stored("a", "ISCOD", "Alternance Data Analyst CRM - Guyancourt (H/F)")
    copy = stored("b", "", "Alternance Data Analyst CRM - Guyancourt (F/H)")
    employer = stored("c", "Acme", "Data analyst")
    db.upsert_offers(conn, [school, copy, employer])
    assert db.mark_schools(conn) == 2
    assert db.mark_schools(conn) == 0  # nothing new to read
    edited = stored("c", "Acme", "Data analyst", "Pour notre entreprise partenaire, un analyste")
    db.upsert_offers(conn, [edited])
    assert db.mark_schools(conn) == 1


def test_connecting_again_takes_no_lock_on_the_offers(conn):
    """A refresh that died while writing once blocked every later start: init_schema() must not
    touch a table that is already up to date."""
    url = conn.info.dsn + " password=radar"
    with db.connect(url) as other, conn.transaction():
        conn.execute("LOCK TABLE offers IN ROW EXCLUSIVE MODE")  # what a refresh holds
        other.execute("SET lock_timeout = '1s'")
        db.init_schema(other)
        with pytest.raises(errors.LockNotAvailable):
            other.execute("ALTER TABLE offers ADD COLUMN IF NOT EXISTS closed_at timestamptz")


def test_a_dead_transaction_ends_by_itself(conn):
    assert conn.execute("SHOW transaction_timeout").fetchone() == ("30min",)
    assert isinstance(conn, psycopg.Connection)
