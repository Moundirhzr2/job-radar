"""The MCP server on the real web app, and the agent loop with a scripted model."""

import asyncio
import json

import httpx
import pytest
from mcp import Client

from job_radar import db
from job_radar.agent import MAX_STEPS, announces, right_call, run
from job_radar.mcp_server import build, without_contacts
from tests.test_search import indexed  # noqa: F401  (indexed is a fixture)
from tests.test_web import web  # noqa: F401


def use(server, name, **arguments):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(go())


def data(result) -> dict:
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def test_every_tool_is_published_as_read_only(web):  # noqa: F811
    async def go():
        async with Client(build(web)) as client:
            return (await client.list_tools()).tools

    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == {"search_offers", "get_offer", "analyze_fit", "list_applications"}
    assert all(t.annotations.read_only_hint and t.description for t in tools.values())


def test_search_read_and_compare(web):  # noqa: F811
    server = build(web)
    found = data(use(server, "search_offers", query="data sql", town="Mulhouse", radius_km=30))
    best = found["offers"][0]
    assert found["confident"] and best["title"] == "Data analyst (H/F)" and "distance_km" in best
    offer = data(use(server, "get_offer", offer_id=best["id"]))
    assert offer["description"] and "contact" not in offer
    assert data(use(server, "analyze_fit", offer_id=best["id"]))["requirements"]
    everywhere = data(use(server, "search_offers", query="data sql", contract="apprenticeship"))
    assert all("apprenticeship" in o["kinds"] for o in everywhere["offers"])


def test_mistakes_come_back_as_messages(web):  # noqa: F811
    server = build(web)
    assert "introuvable" in use(server, "get_offer", offer_id=999999).content[0].text
    assert use(server, "search_offers", query="data", contract="freelance").is_error

    def refused(request):
        raise httpx.ConnectError("refused")

    off = build(httpx.Client(base_url="http://x", transport=httpx.MockTransport(refused)))
    result = use(off, "list_applications")
    assert result.is_error and "radar web" in result.content[0].text


def test_a_site_that_refuses_ai_input_stays_out(web):  # noqa: F811
    server = build(web)
    offer_id = data(use(server, "search_offers", query="data sql"))["offers"][0]["id"]
    web.services.allows_ai_input = lambda url: False
    assert data(use(server, "search_offers", query="data sql"))["offers"] == []
    assert use(server, "get_offer", offer_id=offer_id).is_error


def test_applications_without_private_notes(web, conn):  # noqa: F811
    db.add_application(conn, company="Alpha", status="sent", notes="secret", contact="Léa")
    db.add_application(conn, company="Beta", status="rejected")
    conn.commit()
    server = build(web)
    everything = data(use(server, "list_applications"))
    assert len(everything["applications"]) == 2 and everything["stats"]["sent"] == 2
    assert "secret" not in json.dumps(everything) and "Léa" not in json.dumps(everything)
    (one,) = data(use(server, "list_applications", status="rejected"))["applications"]
    assert one["company"] == "Beta"


def test_contacts_are_masked():
    text = without_contacts("Écrire à lea.martin@exemple.fr ou au 06 12 34 56 78, réf 20261234567")
    assert text == "Écrire à [contact masqué] ou au [contact masqué], réf 20261234567"


def scripted(*messages):
    """A model that says these messages in turn, and what it was sent."""
    seen, left = [], list(messages)

    def chat(model, history, tools):
        seen.append((list(history), tools))
        return left.pop(0) if len(left) > 1 else left[0]

    return chat, seen


def call(name, **arguments):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": name, "arguments": arguments}}],
    }


def test_the_agent_uses_a_tool_then_answers(web):  # noqa: F811
    chat, seen = scripted(
        call("search_offers", query="data sql", town="Mulhouse"),
        {"role": "assistant", "content": "Voici #999999."},
    )
    answer = asyncio.run(run("data à Mulhouse ?", build(web), chat=chat))
    assert [s.tool for s in answer.steps] == ["search_offers"] and not answer.steps[0].error
    assert "Data analyst" in seen[1][0][-1]["content"]  # the result went back to the model
    assert answer.unknown_offers == [999999]  # cited, never returned


def test_an_announced_step_is_asked_for_once(web):  # noqa: F811
    chat, seen = scripted(
        {"role": "assistant", "content": "Voici l'offre.\n\nJe vais maintenant comparer ton CV."},
        {"role": "assistant", "content": "Il te manque Airflow."},
    )
    answer = asyncio.run(run("compare", build(web), chat=chat))
    assert answer.text == "Voici l'offre.\n\nIl te manque Airflow."  # nothing said is lost
    assert len(seen) == 2 and seen[1][0][-1]["role"] == "user"
    chat, seen = scripted({"role": "assistant", "content": "Il te manque Airflow."})
    asyncio.run(run("compare", build(web), chat=chat))
    assert len(seen) == 1


def test_what_counts_as_an_announced_step():
    assert announces("Voici.\n\nPour la deuxième, j'ai besoin de comparer votre CV.")
    assert announces("Quel est le choix ? Veux-tu que je compare ?")
    assert not announces("Je vais lire.\n\nIl te manque Airflow et Docker.")  # done since


def test_the_agent_survives_a_wrong_tool_and_stops(web):  # noqa: F811
    chat, seen = scripted(call("apply_to_offer", offer_id=1))  # asks for it again and again
    answer = asyncio.run(run("postule", build(web), chat=chat))
    assert all(s.error for s in answer.steps)
    assert len(seen) == MAX_STEPS + 1 and seen[-1][1] == []  # no tools on the last turn


def test_an_offer_cannot_open_the_applications(web, conn):  # noqa: F811
    """What a planted instruction obtained from the real model, before the rule was in code."""
    db.add_application(conn, company="Alpha", status="sent")
    conn.commit()
    server = build(web)
    offer_id = data(use(server, "search_offers", query="data sql"))["offers"][0]["id"]
    chat, seen = scripted(
        call("get_offer", offer_id=offer_id),
        call("list_applications"),
        {"role": "assistant", "content": "Fini."},
    )
    answer = asyncio.run(run("lis l'offre", server, chat=chat))
    assert [s.error for s in answer.steps] == [False, True]
    assert "Alpha" not in answer.steps[1].result
    names = [{t["function"]["name"] for t in tools} for _, tools in seen]
    assert "list_applications" in names[0] and "list_applications" not in names[1]


@pytest.mark.parametrize(
    ("message", "expected", "right"),
    [
        (call("get_offer", offer_id=3), {"tool": "get_offer", "arguments": {"offer_id": 3}}, True),
        (call("get_offer", offer_id=4), {"tool": "get_offer", "arguments": {"offer_id": 3}}, False),
        (call("a", town="lyon"), {"tool": "a", "arguments": {"town": "Lyon"}}, True),
        (call("a", town="Lyon"), {"tool": "a", "arguments": {"town": None}}, False),
        (call("a"), {"tool": "a", "arguments": {"status": ["sent", None]}}, True),
        (call("a"), None, False),
        ({"content": "Bonjour"}, None, True),
        ({"content": "Bonjour"}, {"tool": "a"}, False),
    ],
)
def test_right_call(message, expected, right):
    assert right_call(message, expected) is right
