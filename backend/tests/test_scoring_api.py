import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import get_db
from app.demo import seed
from app.scoring import heuristic
from app.scoring.llm import OllamaScorer, parse_json
from app.scoring.service import score_pending

GOOD = {"title": "[Hiring] React + FastAPI MVP", "text": "Contract, remote, budget $5k. Build MVP web app. " * 3,
        "keywords": ["react", "python", "mvp", "budget", "web"], "remote": True,
        "contact": {"emails": ["a@b.test"]}, "extra": {}}
BAD = {"title": "[For Hire] hire me", "text": "My portfolio, full-time preferred", "keywords": [],
       "remote": None, "contact": {"emails": []}, "extra": {}}


def test_heuristic_orders_good_above_bad():
    assert heuristic.score(GOOD).value > 0.8 > 0.1 > heuristic.score(BAD).value


def test_parse_json_tolerates_wrapping_text():
    assert parse_json('Sure! {"score": 70, "rationale": "ok"} done')["score"] == 70


@respx.mock
def test_llm_scorer_and_fallback(db, settings):
    settings.scoring_backend = "auto"
    respx.get(f"{settings.ollama_url}/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": settings.ollama_model}]}))
    chat = respx.post(f"{settings.ollama_url}/api/chat").mock(side_effect=[
        httpx.Response(200, json={"message": {"content": '{"score": 82, "is_client_lead": true, "rationale": "fits"}'}}),
        httpx.Response(500),
    ])
    db.leads.insert_many([{**GOOD, "fingerprint": "g", "source": "t", "source_id": "1", "status": "new", "score": None, "collected_at": 2},
                          {**BAD, "fingerprint": "b", "source": "t", "source_id": "2", "status": "new", "score": None, "collected_at": 1}])
    res = score_pending(db, settings, llm=OllamaScorer(settings, httpx.Client()))
    assert res == {"scored": 2, "llm": 1, "heuristic": 1, "fallbacks": 1}
    good = db.leads.find_one({"title": GOOD["title"]})
    assert good["score"]["backend"].startswith("llm:") and good["score"]["value"] == 0.82
    assert good["status"] == "qualified" and good["baseline_score"]["backend"] == "heuristic"
    assert "SEEKING WORK" in chat.calls[0].request.content.decode()  # rubric was sent


@pytest.fixture
def client(monkeypatch, db, settings):
    seed(db, settings)
    score_pending(db, settings)
    from app.main import app
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _no_real_db(monkeypatch):
    monkeypatch.setenv("USE_MONGOMOCK", "true")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    get_settings.cache_clear()
    get_db.cache_clear()


def test_api_list_label_export_suppress(client):
    r = client.get("/api/leads", params={"sort": "score", "page_size": 5}).json()
    assert r["total"] == 12 and len(r["items"]) == 5 and "text" not in r["items"][0]
    top = r["items"][0]
    assert client.get(f"/api/leads/{top['id']}").json()["text"]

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
