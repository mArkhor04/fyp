"""Live progress, individual post scoring, Exa LinkedIn collector, 'request too large' handling."""

import json
from datetime import datetime, timedelta, timezone
from typing import Iterable

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.collectors import KINDS
from app.collectors.base import Collector, CollectorError
from app.collectors.exa_search import ExaSearchCollector
from app.llm import GroqLLM, LLMRequestTooLarge
from app.llm.groq_client import _Gate
from app.models import RawItem
from app.pipeline.dedup import NearDupIndex
from app.pipeline.ingest import SourceStats, process_items, run_collection
from app.pipeline.progress import Progress, mark_interrupted
from app.pipeline.recency import TimeWindow
from app.scoring.llm import GroqScorer
from app.scoring.post_score import finalize_post_score, score_post
from app.scoring.service import score_pending
from tests.conftest import GROQ_URL, groq_reply

UTC = timezone.utc
NOW = datetime.now(UTC)
def li_url(when: datetime, slug: str = "acme_hiring") -> str:
    """A LinkedIn post URL whose activity id encodes `when` (ms since epoch in the top bits)."""
    return f"https://www.linkedin.com/posts/{slug}-activity-{int(when.timestamp() * 1000) << 22}-AbCd"


LI_POST = li_url(NOW - timedelta(days=2))
CLIENT = "We need a developer to build an online booking web app for our clinic. Budget $3k, remote is fine."


# ---- progress ------------------------------------------------------------------------------

class OkCollector(Collector):
    kind = "ok_fake"

    def collect(self) -> Iterable[RawItem]:
        for i, text in enumerate([CLIENT, CLIENT, "We want an agency to create a Power BI dashboard over our ERP data."]):
            yield RawItem(source=self.name, source_id=f"{self.name}-{i}", url=f"https://ok.test/{self.name}/{i}",
                          title=text[:40], text=text, posted_at=NOW - timedelta(hours=2), date_source="platform_created")


class BrokenCollector(Collector):
    kind = "broken_fake"

    def collect(self) -> Iterable[RawItem]:
        raise CollectorError("platform answered HTTP 503")
        yield  # pragma: no cover


@pytest.fixture
def fake_sources(tmp_path, settings, monkeypatch):
    f = tmp_path / "sources.yaml"
    f.write_text("""sources:
  - {name: good, label: "Good platform", kind: ok_fake, enabled: true}
  - {name: bad, label: "Broken platform", kind: broken_fake, enabled: true}
""")
    settings.sources_file = f
    monkeypatch.setitem(KINDS, "ok_fake", OkCollector)
    monkeypatch.setitem(KINDS, "broken_fake", BrokenCollector)
    return settings


def run_doc(db):
    return db.runs.insert_one({"kind": "pipeline", "status": "running", "events": []}).inserted_id


def test_collection_progress_events_follow_real_execution(db, fake_sources):
    rid = run_doc(db)
    rep = run_collection(db, fake_sources, only=["good", "bad", "nope"], window=TimeWindow.last_days(7), run_id=rid)
    doc = db.runs.find_one({"_id": rid})
    msgs = [(e["seq"], e["stage"], e["level"], e["message"]) for e in doc["events"]]
    assert [s for s, *_ in msgs] == list(range(1, len(msgs) + 1))           # ordered, gap-free
    text = "\n".join(m for *_, m in msgs)
    assert "Initializing lead collection" in msgs[0][3]
    assert "nope cannot run: unknown source" in text
    assert "Collecting posts from Good platform (1/2)" in text
    assert "Good platform finished: 3 post(s) collected" in text
    assert "1 duplicate(s) removed" in text
    assert "heuristic scoring of 2 new post(s) - 2 passed the threshold (35)" in text
    errors = [m for _, _, lvl, m in msgs if lvl == "error"]
    assert errors == ["Broken platform failed after 0 post(s): platform answered HTTP 503"]
    assert msgs[-1][1] == "collected" and "2 new post(s) saved and scored by heuristics: 2 eligible" in msgs[-1][3] and "failed: nope, Broken platform" in msgs[-1][3]
    assert doc["progress"]["current"] == doc["progress"]["total"] == 2
    assert rep.totals()["inserted"] == 2


def test_scoring_progress_reports_batches_and_counts(db, settings):
    settings.groq_api_key, settings.scoring_backend, settings.groq_batch_size = "gsk_test", "llm", 2
    settings.groq_reasoning_effort = ""
    texts = [f"We need a developer to build our {w} web app." for w in ("shop", "clinic", "school")]
    db.leads.insert_many([{"title": "", "text": t, "fingerprint": str(i), "source": "t", "source_id": str(i),
                           "status": "new", "score": None, "collected_at": NOW, "posted_at": NOW,
                           "date_source": "platform_created", "contact": {}, "extra": {}} for i, t in enumerate(texts)]
                         + [{"title": "[For Hire] dev", "text": "available for work", "fingerprint": "s", "source": "t",
                             "source_id": "s", "status": "new", "score": None, "collected_at": NOW, "posted_at": NOW,
                             "date_source": "platform_created", "contact": {}, "extra": {}}])

    def answer(req):
        body = json.loads(req.content)["messages"][1]["content"]
        posts = [p.split("text: <<<\n", 1)[1].split("\n>>>", 1)[0] for p in body.split("\n\nP")]
        return groq_reply({"results": [{"id": f"P{i + 1}", "intent": "looking_to_hire", "lead_type": "project_request",
                                        "is_technical_request": True, "technical_category": "Web Development",
                                        "confidence": 0.9, "hiring_evidence": t, "reasoning": "client",
                                        "criteria": {"hiring_intent": 28, "service_relevance": 24,
                                                     "project_specificity": 8, "business_need": 8,
                                                     "conversion_likelihood": 8}} for i, t in enumerate(posts)]})

    with respx.mock:
        respx.post(GROQ_URL).mock(side_effect=answer)
        rid = db.runs.insert_one({"kind": "score_job", "status": "running", "events": []}).inserted_id
        score_pending(db, settings, llm=GroqScorer(settings, GroqLLM(settings, http_client=httpx.Client())),
                      run_id=rid)
    ev = [e["message"] for e in db.runs.find_one({"_id": rid})["events"]]
    assert ev[0] == "Initializing lead scoring" and ev[1] == "Retrieved 4 post(s) to process"
    assert any("4 post(s) evaluated - 3 eligible for Groq, 1 filtered" in m for m in ev)
    assert any("Skipped 0 post(s) already analyzed" in m and "3 post(s) go on to the Gemini buyer filter, then Groq" in m for m in ev)
    assert any(m.startswith("Sending batch 1/2 to Groq (2 post(s), 0/3") for m in ev)
    assert any(m.startswith("Sending batch 2/2 to Groq (1 post(s), 2/3") for m in ev)
    assert ev[-1].startswith("Scoring completed: 4 evaluated by heuristics, 1 filtered, 3 eligible for Groq - "
                             "3 scored by Groq in 2 request(s)")


def test_empty_scoring_run_and_groq_error_are_reported(db, settings):
    settings.groq_api_key, settings.scoring_backend = "gsk_test", "llm"
    rid = db.runs.insert_one({"kind": "score_job", "status": "running", "events": []}).inserted_id
    score_pending(db, settings, run_id=rid)
    ev = [e["message"] for e in db.runs.find_one({"_id": rid})["events"]]
    assert "Retrieved 0 post(s) to process" in ev and ev[-1].startswith("Scoring completed: 0 evaluated")
    db.leads.insert_one({"title": "", "text": CLIENT, "fingerprint": "x", "source": "t", "source_id": "x",
                         "status": "new", "score": None, "collected_at": NOW, "posted_at": NOW,
                         "date_source": "platform_created", "contact": {}, "extra": {}})
    rid2 = db.runs.insert_one({"kind": "score_job", "status": "running", "events": []}).inserted_id
    with respx.mock:
        respx.post(GROQ_URL).mock(return_value=groq_reply(None, 401))
        res = score_pending(db, settings, llm=GroqScorer(settings, GroqLLM(settings, http_client=httpx.Client())),
                            run_id=rid2)
    ev2 = db.runs.find_one({"_id": rid2})["events"]
    assert res["deferred"] == 1
    assert any(e["level"] == "error" and "Groq stopped answering: LLMAuthError" in e["message"] for e in ev2)


def test_interrupted_runs_are_marked_at_startup(db):
    db.runs.insert_one({"kind": "pipeline", "status": "running", "events": []})
    db.runs.insert_one({"kind": "pipeline", "status": "completed", "events": []})
    assert mark_interrupted(db) == 1
    doc = db.runs.find_one({"status": "interrupted"})
    assert doc["events"][-1]["level"] == "error" and "Interrupted" in doc["events"][-1]["message"]


@pytest.fixture
def api(db, fake_sources):
    from app.config import get_settings
    from app.db import get_db
    from app.main import app
    fake_sources.scoring_backend = "heuristic"
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: fake_sources
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_api_progress_polling_after_and_isolation(api, db):
    r1 = api.post("/api/pipeline/run", json={"sources": ["good"], "window": "24h"}).json()
    r2 = api.post("/api/score").json()          # a separate scoring run
    full = api.get(f"/api/runs/{r1['run_id']}").json()
    assert full["status"] == "completed" and full["events"]
    last = full["events"][3]["seq"]
    newer = api.get(f"/api/runs/{r1['run_id']}", params={"after": last}).json()["events"]
    assert newer and all(e["seq"] > last for e in newer)
    s = api.get(f"/api/runs/{r2['run_id']}").json()
    assert s["kind"] == "score_job" and s["status"] == "completed"
    assert all(e["stage"].startswith("score") for e in s["events"])            # no collection events mixed in
    assert not any("score" in e["stage"] for e in full["events"][:3])


def test_duplicate_run_is_refused_while_one_is_active(api):
    from app.api import routes
    assert routes._job_lock.acquire(blocking=False)
    try:
        assert api.post("/api/score").status_code == 409
        assert api.post("/api/pipeline/run", json={"sources": ["good"]}).status_code == 409
    finally:
        routes._job_lock.release()
    assert api.get("/api/runs/active").json()["active"] is False


# ---- individual post scoring -------------------------------------------------------------------

def test_post_score_rules():
    lead = {"title": "", "text": CLIENT}
    full = {k: 99 for k in ("hiring_intent", "requirements_clarity", "scope_complexity", "budget_signal",
                            "urgency_timeline", "service_match")}
    good = finalize_post_score({"category": "client", "factors": full,
                                "hiring_evidence": "We need a developer to build an online booking web app for our clinic."}, lead)
    assert good["score"] == 100 and good["evidence_verified"]
    assert finalize_post_score({"category": "job_seeker", "factors": full}, lead)["score"] == 0
    assert finalize_post_score({"category": "discussion", "factors": full}, lead)["factors"]["hiring_intent"] == 0
    assert finalize_post_score({"category": "unclear", "factors": full}, lead)["score"] == 40
    fake = finalize_post_score({"category": "client", "factors": full, "hiring_evidence": "We pay $50k for an ERP"}, lead)
    assert fake["score"] == 50 and not fake["evidence_verified"] and fake["hiring_evidence"] == ""
    assert finalize_post_score({"category": "boss", "factors": "x"}, lead)["category"] == "unclear"


@respx.mock
def test_post_score_cache_force_and_independence(db, settings):
    settings.groq_api_key = "gsk_test"
    db.leads.insert_one({"_id": "L1", "title": "", "text": CLIENT, "source": "t",
                         "score": {"value": 0.9, "backend": "llm:groq:x", "assessment": {"decision": "qualified"}}})
    route = respx.post(GROQ_URL).mock(return_value=groq_reply({
        "category": "client", "factors": {"hiring_intent": 25, "requirements_clarity": 10, "scope_complexity": 8,
                                         "budget_signal": 12, "urgency_timeline": 0, "service_match": 20},
        "hiring_evidence": "We need a developer to build an online booking web app for our clinic.",
        "explanation": "Clear request, budget given, no timeline."}))
    llm = GroqLLM(settings, http_client=httpx.Client())
    r1 = score_post(db, settings, db.leads.find_one({"_id": "L1"}), llm)
    assert r1["score"] == 75 and r1["cached"] is False and route.call_count == 1
    assert score_post(db, settings, db.leads.find_one({"_id": "L1"}), llm)["cached"] is True
    assert route.call_count == 1                                                  # no repeat API call
    score_post(db, settings, db.leads.find_one({"_id": "L1"}), llm, force=True)
    assert route.call_count == 2                                                  # explicit rescore
    db.leads.update_one({"_id": "L1"}, {"$set": {"text": CLIENT + " Deadline: January."}})
    assert score_post(db, settings, db.leads.find_one({"_id": "L1"}), llm)["cached"] is False  # content changed
    lead = db.leads.find_one({"_id": "L1"})
    assert lead["score"]["value"] == 0.9 and lead["score"]["assessment"]["decision"] == "qualified"  # untouched
    assert lead["post_score"]["score"] == 75 and json.loads(route.calls[0].request.content)["messages"][0]["content"].startswith("You rate ONE")


def test_post_score_endpoint_errors(api, db, fake_sources):
    fake_sources.groq_api_key = ""
    db.leads.insert_one({"title": "x", "text": CLIENT, "source": "t", "source_id": "1", "fingerprint": "1"})
    lid = str(db.leads.find_one()["_id"])
    assert api.post(f"/api/leads/{lid}/post-score").status_code == 400
    assert api.post("/api/leads/000000000000000000000000/post-score").status_code == 404
    fake_sources.groq_api_key = "gsk_test"
    with respx.mock:
        respx.post(GROQ_URL).mock(return_value=groq_reply(None, 429))
        r = api.post(f"/api/leads/{lid}/post-score")
    assert r.status_code == 503 and "LLMRateLimited" in r.json()["detail"]
    assert "post_score" not in db.leads.find_one()          # a failed call stores nothing


# ---- Exa LinkedIn collector ----------------------------------------------------------------------

EXA = "https://api.exa.ai/search"


@respx.mock
def test_exa_linkedin_collector_request_and_dates(settings):
    settings.exa_api_key = "exa-key"
    route = respx.post(EXA).mock(return_value=httpx.Response(200, json={"results": [
        {"url": LI_POST, "title": "Acme is hiring", "text": "We are looking for a developer to build our app",
         "author": "Acme", "publishedDate": "2026-12-15T00:00:00.000Z"},
        {"url": "https://www.linkedin.com/posts/no-activity-id", "title": "x", "text": "y"},
    ]}))
    c = ExaSearchCollector("exa_li", {"queries": ["need a developer"], "num_results": 500}, settings)
    c.window = TimeWindow.last_days(7)
    items = list(c.collect())
    body = json.loads(route.calls[0].request.content)
    assert route.calls[0].request.headers["authorization"] == "Bearer exa-key"
    assert body["includeDomains"] == ["linkedin.com/posts"] and body["numResults"] == 100
    assert body["startPublishedDate"].endswith("Z") and body["contents"]["text"]["maxCharacters"] == 3000
    assert items[0].date_source == "platform_id"                                      # from the activity id
    assert abs((items[0].posted_at - (NOW - timedelta(days=2))).total_seconds()) < 1
    assert items[0].extra["index_date"].startswith("2026-12-15")                     # Exa date kept, not used
    assert items[1].posted_at is None and items[1].date_source is None


def test_exa_collector_needs_key_and_reports_auth_errors(settings):
    with pytest.raises(CollectorError, match="EXA_API_KEY"):
        list(ExaSearchCollector("e", {"queries": ["q"]}, settings).collect())
    settings.exa_api_key = "bad"
    with respx.mock:
        respx.post(EXA).mock(return_value=httpx.Response(401, json={"error": "invalid key"}))
        with pytest.raises(CollectorError, match="rejected EXA_API_KEY"):
            list(ExaSearchCollector("e", {"queries": ["q"]}, settings).collect())


@respx.mock
def test_linkedin_posts_share_the_pipeline_dedup_and_recency(db, settings):
    """The same LinkedIn post from Exa API and from the Agent-Reach route is stored once."""
    settings.exa_api_key = "k"
    old_post = li_url(NOW - timedelta(days=400), "old_x")
    respx.post(EXA).mock(return_value=httpx.Response(200, json={"results": [
        {"url": LI_POST, "title": "Acme is hiring", "text": "We are looking for a developer to build our app"},
        {"url": old_post, "title": "old", "text": "We are looking for a developer to build our old app"}]}))
    c = ExaSearchCollector("exa_li", {"queries": ["q"]}, settings)
    window = TimeWindow.last_days(30)
    c.window = window
    st = SourceStats()
    process_items(db, settings, c.collect(), st, NearDupIndex(), window=window)
    assert (st.inserted, st.stale) == (1, 1)                   # same recency gate as every source
    from app.collectors.agent_reach import linkedin_activity_time
    again = RawItem(source="ar_linkedin_posts", source_id=LI_POST, url=LI_POST.replace("www.", ""), title="Acme",
                    text="different snippet text from the other search route about building an app",
                    posted_at=linkedin_activity_time(LI_POST), date_source="platform_id")
    st2 = SourceStats()
    process_items(db, settings, [again], st2, NearDupIndex(), window=window)
    assert st2.dup_url == 1                                    # same post via another route -> one lead
    assert db.leads.count_documents({}) == 1


# ---- Groq 'request too large' -------------------------------------------------------------------

@respx.mock
def test_request_too_large_learns_cap_and_batch_is_split(db, settings):
    settings.groq_api_key, settings.scoring_backend, settings.groq_batch_size = "gsk_test", "llm", 5
    settings.groq_reasoning_effort, settings.groq_max_retries = "", 0
    _Gate.output_cap.clear()
    too_large = httpx.Response(429, json={"error": {"message": "Request too large for model `m` in organization `o` "
                               "service tier `on_demand` on output tokens per minute (OTPM): Limit 1000, Requested 2050."}})
    texts = [f"We need a developer to build our {w} web app." for w in ("shop", "clinic")]
    db.leads.insert_many([{"title": "", "text": t, "fingerprint": str(i), "source": "t", "source_id": str(i),
                           "status": "new", "score": None, "collected_at": NOW, "posted_at": NOW,
                           "date_source": "platform_created", "contact": {}, "extra": {}} for i, t in enumerate(texts)])

    def one(req):
        body = json.loads(req.content)
        if body["max_completion_tokens"] > 900:
            return too_large
        post = body["messages"][1]["content"].split("text: <<<\n", 1)[1].split("\n>>>", 1)[0]
        return groq_reply({"results": [{"id": "P1", "intent": "looking_to_hire", "lead_type": "project_request",
                                        "is_technical_request": True, "technical_category": "Web Development",
                                        "confidence": 0.9, "hiring_evidence": post, "reasoning": "c",
                                        "criteria": {"hiring_intent": 28, "service_relevance": 24,
                                                     "project_specificity": 8, "business_need": 8,
                                                     "conversion_likelihood": 8}}]})

    route = respx.post(GROQ_URL).mock(side_effect=one)
    scorer = GroqScorer(settings, GroqLLM(settings, http_client=httpx.Client()))
    res = score_pending(db, settings, llm=scorer)
    assert res["llm"] == 2 and res["deferred"] == 0 and res["fallbacks"] == 0
    assert _Gate.output_cap[scorer.model] == 900
    assert all(json.loads(c.request.content)["max_completion_tokens"] <= 900 for c in route.calls[1:])
    assert list(map(len, scorer.batches([{"text": "a"}] * 5))) == [1] * 5     # later runs size batches to fit
    with pytest.raises(LLMRequestTooLarge):
        route.mock(return_value=too_large)
        GroqLLM(settings, http_client=httpx.Client()).chat([{"role": "user", "content": "x"}])
    _Gate.output_cap.clear()
