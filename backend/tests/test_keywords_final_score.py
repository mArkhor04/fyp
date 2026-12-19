"""Custom collection keywords (validation -> API -> collectors -> platform queries) and the
single final lead score shown in the dashboard."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.collectors.agent_reach import AgentReachCollector
from app.collectors.exa_search import ExaSearchCollector
from app.collectors.github_api import GitHubIssuesCollector
from app.collectors.hn_algolia import HNAlgoliaCollector
from app.collectors.keywords import (KeywordError, core_terms, keyword_queries, matching_keywords, plan_for,
                                     validate_keywords)
from app.collectors.reddit_api import RedditAPICollector
from app.collectors.rss_feed import RSSCollector
from app.pipeline.ingest import run_collection
from app.scoring.final import final_summary
from tests.test_collectors import fake_cli

NOW = datetime.now(timezone.utc)


def li_url(slug="post", hours_ago=2):
    """A LinkedIn post URL whose activity id encodes a recent creation time."""
    ms = int((NOW - timedelta(hours=hours_ago)).timestamp() * 1000)
    return f"https://www.linkedin.com/posts/someone_{slug}-activity-{ms << 22}-AbCd"


# ---- validation ----------------------------------------------------------------------------------

def test_one_and_multiple_keywords_are_cleaned_in_order():
    assert validate_keywords(["  react   native app "]) == ["react native app"]
    assert validate_keywords(["AI chatbot", 'Power BI "dashboard"', "MVP"]) == ["AI chatbot", "Power BI dashboard", "MVP"]
    assert validate_keywords(None) == [] and validate_keywords([]) == []


@pytest.mark.parametrize("bad,msg", [
    (["react", "  "], "keyword 2 is empty"),
    (["React Native", "react   native"], "duplicate keyword"),
    (["x"], "too short"),
    (["a" * 101], "too long"),
    ([f"kw {i}" for i in range(11)], "at most 10"),
])
def test_invalid_keywords_are_rejected(bad, msg):
    with pytest.raises(KeywordError, match=msg):
        validate_keywords(bad)


# ---- per-platform query formats ------------------------------------------------------------------

def test_queries_are_adapted_to_each_platform():
    kws = ["react native app", "looking for a Power BI consultant"]
    q = lambda kind, o: [x for _, x in keyword_queries(kind, o, kws)]  # noqa: E731
    assert q("agent_reach", {"channel": "web"}) == [
        "client looking for a freelancer or agency for react native app - paid project",
        "looking for a Power BI consultant"]                                   # already phrased as a request
    assert q("agent_reach", {"channel": "web", "linkedin_posts": True})[0] == \
        "looking for a freelancer or agency for react native app"
    assert q("agent_reach", {"channel": "twitter", "backend": "opencli"})[1] == \
        '"Power BI consultant" ("looking for" OR hiring OR "need someone")'
    assert q("agent_reach", {"channel": "reddit", "backend": "public-web"}) == \
        ["[Hiring] react native app", "[Hiring] Power BI consultant"]
    assert q("hn_algolia", {}) == ["react native app", "Power BI consultant"]   # every word must match
    assert q("github_issues", {})[:2] == ['react native app label:bounty is:issue is:open',
                                          'react native app "looking for" is:issue is:open']
    assert q("agent_reach", {"channel": "v2ex", "action": "node"}) == [] and q("rss", {}) == []
    assert core_terms("We need someone to build an AI chatbot") == "build AI chatbot"


def test_plan_reports_search_filter_and_built_in():
    web = plan_for("agent_reach", {"channel": "web", "queries": ["built in"]}, ["crm"])
    assert web["uses"] == "keywords" and web["queries"] == [
        "client looking for a freelancer or agency for crm - paid project"]
    assert plan_for("agent_reach", {"channel": "web", "queries": ["built in"]}, [])["queries"] == ["built in"]
    v2 = plan_for("agent_reach", {"channel": "v2ex", "action": "node"}, ["crm"])
    assert v2["uses"] == "keyword_filter" and "no search" in v2["limitation"] and v2["filter"] == ["crm"]
    fb = plan_for("agent_reach", {"channel": "facebook", "backend": "public-web"}, ["crm"])
    assert "recency filter rejects" in fb["limitation"]


def test_filter_matching_handles_text_without_spaces():
    """Real V2EX case: Chinese has no spaces, so '小程序' sits inside a longer run of characters."""
    assert matching_keywords("求开发一个微信小程序，预算5千", ["小程序"]) == ["小程序"]
    assert matching_keywords("We said no", ["ai"]) == []                    # Latin words still need a word start


def test_filter_matching_needs_all_main_terms():
    assert matching_keywords("We need a React Native developer for our app", ["react native", "flutter"]) == ["react native"]
    assert matching_keywords("Looking for a Power BI expert", ["looking for a Power BI consultant"]) == []
    assert matching_keywords("Power BI consultant wanted", ["looking for a Power BI consultant"]) == \
        ["looking for a Power BI consultant"]


# ---- keywords reach the real discovery calls ----------------------------------------------------

def test_linkedin_search_uses_the_keywords_not_the_built_in_queries(settings, monkeypatch):
    url = li_url()
    calls = fake_cli(monkeypatch, {})

    def respond(argv):
        return {"ok": True, "items": [{"title": "Need a Power BI dev", "url": url, "text": "Need a Power BI dev"}]} \
            if "Power BI" in argv[3] else {"ok": True, "items": []}

    import app.collectors.agent_reach as ar
    import subprocess

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(respond(argv)), stderr="")
    monkeypatch.setattr(ar.subprocess, "run", run)

    c = AgentReachCollector("ar_linkedin_posts", {"channel": "web", "action": "search", "linkedin_posts": True,
                                                  "queries": ["BUILT-IN QUERY"]}, settings)
    c.keywords = ["Power BI dashboard", "react native app"]
    items = list(c.collect())
    sent = [a[3] for a in calls]
    assert len(sent) == 2 and not any("BUILT-IN" in q for q in sent)
    assert all(q.startswith("site:linkedin.com/posts/ looking for a freelancer or agency for ") for q in sent)
    assert "Power BI dashboard" in sent[0] and "react native app" in sent[1] and "since" in sent[0]
    assert len(items) == 1 and items[0].extra["keyword"] == "Power BI dashboard"

    calls.clear()                                       # no keywords: the built-in query, as before
    c.keywords = []
    list(c.collect())
    assert [a[3] for a in calls][0].startswith("site:linkedin.com/posts/ BUILT-IN QUERY")


def test_v2ex_cannot_search_so_keywords_filter_its_board(settings, monkeypatch):
    fake_cli(monkeypatch, {("v2ex", "node", "outsourcing"): {"ok": True, "items": [
        {"title": "求 React Native 开发 外包", "url": "https://www.v2ex.com/t/1", "text": "预算 2万",
         "published_at": NOW.isoformat()},
        {"title": "求 Python 爬虫", "url": "https://www.v2ex.com/t/2", "text": "预算", "published_at": NOW.isoformat()}]}})
    c = AgentReachCollector("ar_v2ex", {"channel": "v2ex", "action": "node", "nodes": ["outsourcing"]}, settings)
    assert len(list(c.collect())) == 2
    c.keywords = ["react native"]
    got = list(c.collect())
    assert [i.url for i in got] == ["https://www.v2ex.com/t/1"] and got[0].extra["keywords_matched"] == ["react native"]


@respx.mock
def test_exa_github_hn_reddit_send_the_keywords(settings):
    settings.exa_api_key, settings.reddit_client_id, settings.reddit_client_secret = "exa", "id", "sec"
    exa = respx.post("https://api.exa.ai/search").mock(return_value=httpx.Response(200, json={"results": []}))
    c = ExaSearchCollector("exa", {"queries": ["BUILT-IN"], "delay_seconds": 0}, settings)
    c.keywords = ["shopify store"]
    list(c.collect())
    assert json.loads(exa.calls[0].request.content)["query"] == "looking for a freelancer or agency for shopify store"

    gh = respx.get("https://api.github.com/search/issues").mock(return_value=httpx.Response(200, json={"items": []}))
    g = GitHubIssuesCollector("gh", {}, settings)
    g.keywords = ["stripe integration"]
    list(g.collect())
    assert [c.request.url.params["q"].split(" created:")[0] for c in gh.calls] == [
        "stripe integration label:bounty is:issue is:open", 'stripe integration "looking for" is:issue is:open']

    respx.get("https://hn.algolia.com/api/v1/search_by_date", params={"tags": "story,author_whoishiring"}).mock(
        return_value=httpx.Response(200, json={"hits": [{"objectID": "9", "title": "Ask HN: Who is hiring? (December 2026)",
                                                          "created_at_i": 1}]}))
    hn = respx.get("https://hn.algolia.com/api/v1/search_by_date", params={"tags": "comment,story_9"}).mock(
        return_value=httpx.Response(200, json={"nbPages": 1, "hits": [
            {"objectID": "5", "parent_id": 9, "comment_text": "Acme | React Native | Remote", "created_at_i": 1}]}))
    h = HNAlgoliaCollector("hn", {"threads": ["who_is_hiring"]}, settings)
    h.keywords = ["looking for react native"]
    items = list(h.collect())
    assert hn.calls[0].request.url.params["query"] == "react native" and items[0].extra["keyword"] == "looking for react native"

    respx.post("https://www.reddit.com/api/v1/access_token").mock(
        return_value=httpx.Response(200, json={"access_token": "t"}))
    rs = respx.get("https://oauth.reddit.com/r/forhire/search").mock(
        return_value=httpx.Response(200, json={"data": {"children": []}}))
    r = RedditAPICollector("rd", {"subreddits": ["forhire"], "delay_seconds": 0}, settings)
    r.keywords = ["wordpress"]
    list(r.collect())
    p = rs.calls[0].request.url.params
    assert p["q"] == "wordpress" and p["restrict_sr"] == "1" and p["sort"] == "new"


@respx.mock
def test_rss_feed_is_filtered_by_keywords(settings):
    feed = f"""<rss><channel>
      <item><title>Tender: website redesign</title><link>https://t.test/1</link><description>CMS</description>
        <pubDate>{NOW.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate></item>
      <item><title>Tender: road repair</title><link>https://t.test/2</link><description>asphalt</description>
        <pubDate>{NOW.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate></item></channel></rss>"""
    respx.get("https://feed.test/rss").mock(return_value=httpx.Response(200, text=feed))
    c = RSSCollector("rss", {"url": "https://feed.test/rss"}, settings)
    c.keywords = ["website"]
    assert [i.url for i in c.collect()] == ["https://t.test/1"]


def test_run_collection_records_keywords_and_plan(db, settings, monkeypatch):
    fake_cli(monkeypatch, {})
    c = AgentReachCollector("ar_web", {"channel": "web", "queries": ["built in"]}, settings)
    run_collection(db, settings, collectors=[c], keywords=["crm system"])
    run = db.runs.find_one({"kind": "collect"}) or db.runs.find_one()
    assert c.keywords == ["crm system"] and run["keywords"] == ["crm system"]
    assert run["keyword_plan"]["ar_web"]["queries"] == [
        "client looking for a freelancer or agency for crm system - paid project"]


# ---- API: run with keywords, validation, history, plan --------------------------------------------

@pytest.fixture
def api(db, settings):
    from app.config import get_settings
    from app.db import get_db
    from app.main import app
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _run_bodies(monkeypatch):
    """Capture the keywords the background pipeline receives (no network)."""
    import app.api.routes as routes
    got = []
    monkeypatch.setattr(routes, "run_collection",
                        lambda db, s, **kw: got.append(kw["keywords"]) or __import__("app.pipeline.ingest",
                                                                                     fromlist=["RunReport"]).RunReport(
                            started_at=NOW))
    return got


def test_api_runs_with_keywords_and_remembers_them(api, db, monkeypatch):
    got = _run_bodies(monkeypatch)
    k = api.get("/api/collection/keywords").json()
    assert k["defaults"] and k["last_used"] is None and k["initial"] == k["defaults"]

    r = api.post("/api/pipeline/run", json={"sources": ["ar_linkedin_posts"], "window": "7d", "score": False,
                                            "keywords": ["react native app"]})
    assert r.status_code == 200 and r.json()["keywords"] == ["react native app"]
    r2 = api.post("/api/pipeline/run", json={"sources": ["ar_linkedin_posts", "hn_whoishiring"], "window": "7d",
                                             "score": False, "keywords": ["Power BI dashboard", "AI chatbot"]})
    assert r2.status_code == 200
    assert got == [["react native app"], ["Power BI dashboard", "AI chatbot"]]
    run = db.runs.find_one({"_id": __import__("bson").ObjectId(r2.json()["run_id"])})
    assert run["keywords"] == ["Power BI dashboard", "AI chatbot"]

    k = api.get("/api/collection/keywords").json()
    assert k["last_used"] == k["initial"] == ["Power BI dashboard", "AI chatbot"]
    assert {h["keyword"] for h in k["history"]} == {"react native app", "Power BI dashboard", "AI chatbot"}

    assert api.delete("/api/collection/keywords/history", params={"keyword": "REACT native app"}).status_code == 200
    assert "react native app" not in {h["keyword"] for h in api.get("/api/collection/keywords").json()["history"]}

    api.post("/api/pipeline/run", json={"sources": ["ar_linkedin_posts"], "window": "7d", "score": False})
    assert got[-1] == [] and api.get("/api/collection/keywords").json()["last_used"] == []   # built-in queries


@pytest.mark.parametrize("kws,msg", [(["ok", ""], "empty"), (["CRM", "crm"], "duplicate")])
def test_api_rejects_invalid_keywords_before_starting(api, db, kws, msg):
    r = api.post("/api/pipeline/run", json={"sources": ["ar_linkedin_posts"], "window": "7d", "keywords": kws})
    assert r.status_code == 400 and msg in r.json()["detail"] and db.runs.count_documents({}) == 0


def test_api_plan_preview(api):
    r = api.post("/api/collection/keywords/plan", json={"sources": ["ar_linkedin_posts", "ar_v2ex_outsourcing"],
                                                        "keywords": ["shopify"]}).json()
    li, v2 = r["sources"]
    assert li["uses"] == "keywords" and li["queries"] == ["looking for a freelancer or agency for shopify"]
    assert v2["uses"] == "keyword_filter" and v2["limitation"]
    assert api.post("/api/collection/keywords/plan", json={"sources": ["nope"], "keywords": []}).status_code == 400


# ---- final score ---------------------------------------------------------------------------------------

def _lead(**kw):
    return {"title": "t", "text": "x", "fingerprint": kw.pop("fp", "f"), "source": "s", "source_id": kw.pop("sid", "1"),
            "status": "new", "score": None, "collected_at": NOW, "posted_at": NOW - timedelta(hours=1),
            "date_source": "platform_id", "contact": {}, "extra": {}, **kw}


GROQ = {"value": 0.82, "backend": "llm:groq:openai/gpt-oss-120b", "rationale": "Clear paid project",
        "assessment": {"decision": "qualified", "intent": "looking_to_hire", "is_potential_client": True,
                       "lead_type": "project_request", "confidence": 0.9}}
FILTERED = {"value": 0.05, "backend": "heuristic-filter", "rationale": "Not sent to Groq. job seeker",
            "assessment": {"decision": "rejected", "intent": "offering_services", "lead_type": "job_seeker"}}


def test_final_summary_for_every_stage():
    assert final_summary(_lead())["status"] == "not_scored"
    a = final_summary(_lead(ai_status="pending"))
    assert a["status"] == "awaiting_ai" and a["value"] is None and a["label"] == "Not scored"
    g = final_summary(_lead(score=GROQ, ai_status="analyzed", heuristic={"score": 70}))
    assert (g["value"], g["decision"], g["by_ai"], g["classification"]) == (82, "qualified", True, "potential_client")
    assert g["source"] == "Groq AI (openai/gpt-oss-120b)" and g["value"] != 70     # never the heuristic score
    f = final_summary(_lead(score=FILTERED, ai_status="filtered", heuristic={"score": 12}))
    assert (f["value"], f["by_ai"], f["classification"]) == (5, False, "job_seeker")
    assert "not sent to Groq" in f["source"]
    d = final_summary(_lead(score={**FILTERED, "assessment": {"decision": "rejected", "intent": "discussion"}}))
    assert d["classification_label"] == "General discussion"


def test_list_and_detail_carry_the_same_final_score(api, db):
    db.leads.insert_many([_lead(sid="a", fp="a", score=GROQ, ai_status="analyzed"),
                          _lead(sid="b", fp="b", ai_status="pending"),
                          _lead(sid="c", fp="c", score=FILTERED, ai_status="filtered")])
    items = api.get("/api/leads", params={"window": "7d"}).json()["items"]
    by = {i["source_id"]: i["final"] for i in items}
    assert [i["source_id"] for i in items][0] == "a"                              # sorted by final score
    assert by["a"]["value"] == 82 and by["b"]["status"] == "awaiting_ai" and by["c"]["value"] == 5
    for i in items:
        assert api.get(f"/api/leads/{i['id']}").json()["final"] == i["final"]
    assert db.leads.find_one({"source_id": "a"}).get("final") is None             # derived, never stored
