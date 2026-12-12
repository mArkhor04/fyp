"""Groq integration (official SDK, HTTP mocked), scoring service and the REST API."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import get_db
from app.demo import seed
from app.llm import GroqLLM, LLMAuthError, LLMInvalidResponse, LLMRateLimited, LLMTimeout, parse_json_object
from app.scoring import heuristic
from app.scoring.llm import GroqScorer
from app.scoring.service import score_pending
from tests.conftest import GROQ_URL, groq_reply

NOW = datetime.now(timezone.utc)
GOOD = {"title": "[Hiring] React + FastAPI MVP",
        "text": "We need a developer to build an MVP web app for our startup. Contract, remote, budget $5k.",
        "keywords": ["react", "python", "mvp", "budget", "web"], "remote": True,
        "contact": {"emails": ["a@b.test"]}, "extra": {}}
BAD = {"title": "[For Hire] hire me", "text": "My portfolio, full-time preferred", "keywords": [],
       "remote": None, "contact": {"emails": []}, "extra": {}}
CLIENT_JSON = {
    "intent": "looking_to_hire", "lead_type": "project_request", "author_role": "client",
    "is_technical_request": True, "technical_category": "Web Development",
    "project_description": "MVP web app", "confidence": 0.92,
    "hiring_evidence": "We need a developer to build an MVP web app for our startup.",
    "reasoning": "Startup wants an MVP built.",
    "criteria": {"hiring_intent": 29, "service_relevance": 24, "project_specificity": 10,
                 "business_need": 12, "conversion_likelihood": 13}}


@pytest.fixture
def groq_settings(settings):
    settings.groq_api_key = "gsk_test"
    settings.groq_model = "openai/gpt-oss-120b"
    settings.scoring_backend = "auto"
    settings.groq_batch_size = 1      # these tests mock one answer per post; batching is tested below
    settings.groq_reasoning_effort = ""
    return settings


def llm(settings):
    return GroqLLM(settings, http_client=httpx.Client())


def lead_doc(base, sid, days=1):
    return {**base, "fingerprint": sid, "source": "t", "source_id": sid, "status": "new", "score": None,
            "collected_at": NOW, "posted_at": NOW - timedelta(days=days), "date_source": "platform_created"}


# --- GroqLLM ------------------------------------------------------------------------

def test_parse_json_object_tolerates_fences_and_text():
    assert parse_json_object('```json\n{"a": 1}\n```')["a"] == 1
    assert parse_json_object('Sure! {"score": 70} done')["score"] == 70
    with pytest.raises(ValueError):
        parse_json_object("no json here")


@respx.mock
def test_groq_request_uses_configured_model_json_mode_and_key(groq_settings):
    groq_settings.groq_scoring_model = "qwen/qwen3-32b"
    route = respx.post(GROQ_URL).mock(return_value=groq_reply({"ok": True}))
    out = llm(groq_settings).chat_json("system says JSON", "hi", purpose="scoring")
    req = route.calls[0].request
    body = json.loads(req.content)
    assert out == {"ok": True}
    assert body["model"] == "qwen/qwen3-32b" and body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.0 and req.headers["authorization"] == "Bearer gsk_test"


@respx.mock
def test_groq_error_mapping(groq_settings):
    route = respx.post(GROQ_URL)
    route.mock(return_value=groq_reply(None, 429))
    with pytest.raises(LLMRateLimited):
        llm(groq_settings).chat_json("JSON", "x")
    from app.llm.groq_client import _Gate
    _Gate.wait_until = 0.0   # the 429 above made the client wait for the reset; skip that here
    route.mock(return_value=groq_reply(None, 401))
    with pytest.raises(LLMAuthError):
        llm(groq_settings).chat_json("JSON", "x")
    route.mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(LLMTimeout):
        llm(groq_settings).chat_json("JSON", "x")


@respx.mock
def test_groq_invalid_json_is_repaired_once_then_fails(groq_settings):
    route = respx.post(GROQ_URL).mock(side_effect=[groq_reply("not json"), groq_reply({"fixed": 1})])
    assert llm(groq_settings).chat_json("JSON", "x") == {"fixed": 1}
    assert "not valid JSON" in json.loads(route.calls[1].request.content)["messages"][-1]["content"]
    route.mock(side_effect=[groq_reply("nope"), groq_reply("still nope")])
    with pytest.raises(LLMInvalidResponse):
        llm(groq_settings).chat_json("JSON", "x")


def test_no_api_key_is_not_configured(settings):
    assert not GroqLLM(settings).configured() and not GroqScorer(settings).available()


# --- scoring service ------------------------------------------------------------------------

@respx.mock
def test_score_pending_with_groq(db, groq_settings):
    route = respx.post(GROQ_URL).mock(side_effect=[
        groq_reply(CLIENT_JSON),
        groq_reply({**CLIENT_JSON, "intent": "offering_services", "lead_type": "job_seeker",
                    "hiring_evidence": "", "confidence": 0.95}),
    ])
    db.leads.insert_many([lead_doc(GOOD, "g"), lead_doc(BAD, "b")])
    res = score_pending(db, groq_settings, llm=GroqScorer(groq_settings, llm(groq_settings)))
    # the [For Hire] post is rejected by the deterministic pre-filter: Groq is called once
    assert res["llm"] == 1 and res["prefiltered"] == 1 and res["qualified"] == 1 and res["rejected"] == 1
    assert route.call_count == 1
    good = db.leads.find_one({"source_id": "g"})
    a = good["score"]["assessment"]
    assert good["status"] == "qualified" and good["score"]["backend"] == "llm:groq:openai/gpt-oss-120b"
    assert a["relevance_score"] == 88 and a["hiring_evidence"].startswith("We need a developer")
    assert a["publication_date"] and a["recency_valid"] is True
    assert good["baseline_score"]["backend"] == "heuristic"
    bad = db.leads.find_one({"source_id": "b"})
    assert bad["score"]["value"] == 0 and bad["status"] == "scored"
    system = json.loads(route.calls[0].request.content)["messages"][0]["content"]
    assert "offering_services" in system and "hiring_evidence" in system  # rubric was sent


@respx.mock
def test_rate_limit_defers_remaining_leads_instead_of_downgrading(db, groq_settings):
    respx.post(GROQ_URL).mock(side_effect=[groq_reply(CLIENT_JSON), groq_reply(None, 429)])
    db.leads.insert_many([lead_doc(GOOD, "1"), lead_doc(GOOD, "2"), lead_doc(GOOD, "3")])
    res = score_pending(db, groq_settings, llm=GroqScorer(groq_settings, llm(groq_settings)))
    assert res["llm"] == 1 and res["deferred"] == 2 and res["heuristic"] == 0
    assert db.leads.count_documents({"score": None}) == 2           # retried next run
    assert "LLMRateLimited" in db.runs.find_one({"kind": "score"})["llm_error"]


@respx.mock
def test_invalid_answer_falls_back_to_heuristic_for_that_lead(db, groq_settings):
    respx.post(GROQ_URL).mock(side_effect=[groq_reply("garbage"), groq_reply("garbage")])
    db.leads.insert_one(lead_doc(GOOD, "1"))
    res = score_pending(db, groq_settings, llm=GroqScorer(groq_settings, llm(groq_settings)))
    lead = db.leads.find_one()
    assert res["fallbacks"] == 1 and res["heuristic"] == 1
    assert lead["score"]["backend"] == "heuristic" and lead["score"]["assessment"]["llm_fallback"] is True


def test_auto_without_key_uses_heuristic(db, settings):
    settings.scoring_backend = "auto"
    db.leads.insert_one(lead_doc(GOOD, "1"))
    assert score_pending(db, settings)["heuristic"] == 1


def test_llm_mode_without_key_is_a_config_error(db, settings):
    from app.llm import LLMNotConfigured
    settings.scoring_backend = "llm"
    with pytest.raises(LLMNotConfigured):
        score_pending(db, settings)


def test_heuristic_orders_good_above_bad():
    assert heuristic.score(GOOD).value >= 0.6 > 0.0 == heuristic.score(BAD).value


# --- REST API -----------------------------------------------------------------------------------

@pytest.fixture
def client(db, settings):
    seed(db, settings)
    score_pending(db, settings)
    from app.main import app
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_api_list_label_export_suppress(client):
    r = client.get("/api/leads", params={"sort": "score", "page_size": 5}).json()
    assert r["total"] == 12 and len(r["items"]) == 5 and "text" not in r["items"][0]
    top = r["items"][0]
    detail = client.get(f"/api/leads/{top['id']}").json()
    assert detail["text"] and detail["recency_now"]["recency_valid"] is True
    assert detail["score"]["assessment"]["decision"] == "qualified"

    # label a high-scoring lead irrelevant -> rejected (manual label wins)
    assert client.post(f"/api/leads/{top['id']}/label", json={"relevant": False, "reviewer": "ali"}).json()["status"] == "rejected"
    assert client.get("/api/stats").json()["labelled"] == 1
    csv_text = client.get("/api/labels/export").text
    assert csv_text.splitlines()[0].startswith("id,source,title") and len(csv_text.splitlines()) >= 2
    assert client.delete(f"/api/leads/{top['id']}/label").json()["status"] == "qualified"

    out = client.post("/api/suppression", json={"value": "founders@datapeak.test"}).json()
    assert out["purged_leads"] == 1
    assert client.get("/api/leads", params={"q": "datapeak"}).json()["total"] == 0

    pol = client.get("/api/sources").json()["agent_reach_policy"]
    assert "linkedin" in pol["blocked"] and "web" in pol["allowed"]
    assert client.get("/api/leads/notanid").status_code == 404


def test_api_demo_decisions_and_lead_export(client):
    by = lambda d: client.get("/api/leads", params={"decision": d, "page_size": 50}).json()["items"]
    qualified = {i["title"] for i in by("qualified")}
    rejected = {i["title"] for i in by("rejected")}
    assert any("Flutter" in t for t in qualified) and any("Shopify" in t for t in qualified)
    assert any("[For Hire]" in t for t in rejected)                    # job seeker
    assert any("Full-time" in t for t in rejected)                     # employee job ads
    rows = client.get("/api/leads/export/all", params={"fmt": "json"}).json()
    assert rows and all(r["decision"] == "qualified" and r["publication_date"] and r["source_url"]
                        and r["text"] for r in rows)


def test_llm_status(client):
    s = client.get("/api/llm/status").json()
    assert s["provider"] == "groq" and s["configured"] is False and s["model"]
