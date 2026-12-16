"""Time windows, Agent-Reach routes/policy/catalogue, source selection, deletion,
and the Groq efficiency features (pre-filter, cache, batching, usage, budget)."""

import json
from datetime import datetime, timedelta, timezone
from typing import Iterable

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.collectors import KINDS, build_collectors_checked
from app.collectors.agent_reach import (AgentReachClient, AgentReachCollector, PolicyViolation, check_policy,
                                        twitter_snowflake_time)
from app.collectors.base import Collector
from app.llm import GroqLLM, LLMModelNotFound, LLMNotConfigured
from app.models import RawItem
from app.pipeline.dedup import NearDupIndex
from app.pipeline.ingest import SourceStats, process_items
from app.pipeline.recency import RecencyReason, TimeWindow, WindowError, check_recency
from app.scoring.llm import GroqScorer
from app.scoring.service import expire_stale, score_pending
from tests.conftest import GROQ_URL, groq_reply
from tests.test_collectors import fake_cli

UTC = timezone.utc
NOW = datetime.now(UTC)
CLIENT = "We need a developer to build an online booking web app for our clinic. Budget $3k, remote is fine."
SEEKER = "[For Hire] Python developer, 5 years experience, available for work."


# ---- time windows -------------------------------------------------------------------------

@pytest.mark.parametrize("preset,hours", [("1h", 1), ("6h", 6), ("12h", 12), ("24h", 24), ("3d", 72),
                                          ("7d", 168), ("14d", 336), ("30d", 720)])
def test_presets(preset, hours):
    assert TimeWindow.from_request(preset=preset).max_age == timedelta(hours=hours)


def test_last_24h_excludes_two_day_old_post():
    w = TimeWindow.from_request(preset="24h")
    assert check_recency(NOW - timedelta(hours=23), w, NOW).valid
    assert check_recency(NOW - timedelta(days=2), w, NOW).reason == RecencyReason.STALE


def test_last_7_days():
    w = TimeWindow.from_request(preset="7d")
    assert check_recency(NOW - timedelta(days=6, hours=23), w, NOW).valid
    assert not check_recency(NOW - timedelta(days=8), w, NOW).valid


def test_custom_range_is_inclusive_and_bounded():
    w = TimeWindow.from_request(start="2026-12-01T00:00:00Z", end="2026-12-05T00:00:00+00:00", now=NOW)
    assert check_recency(datetime(2026, 12, 3, tzinfo=UTC), w, NOW).valid
    assert check_recency(datetime(2026, 11, 30, 23, tzinfo=UTC), w, NOW).reason == RecencyReason.STALE
    assert check_recency(datetime(2026, 12, 6, tzinfo=UTC), w, NOW).reason == RecencyReason.AFTER_END
    # +05:00 wall time 04:30 on Dec 5 = 23:30 UTC on Dec 4 -> inside
    assert check_recency(datetime(2026, 12, 5, 4, 30, tzinfo=timezone(timedelta(hours=5))), w, NOW).valid


@pytest.mark.parametrize("kw", [dict(preset="2y"), dict(hours=0), dict(hours=-1), dict(hours=99999),
                                dict(start="nonsense"), dict(start="2026-12-05T00:00Z", end="2026-12-01T00:00Z"),
                                dict(end="2026-12-01T00:00Z"), dict(start="2099-01-01T00:00Z")])
def test_invalid_windows_are_refused(kw):
    with pytest.raises(WindowError):
        TimeWindow.from_request(now=NOW, **kw)


def raw(sid, hours, src="s", date_source="platform_created", text=CLIENT):
    return RawItem(source=src, source_id=sid, url=f"https://x.test/{sid}", title=f"Clinic app {sid}",
                   text=f"{text} ref {sid}" + " x" * int(sid), posted_at=NOW - timedelta(hours=hours),
                   date_source=date_source)


def test_ingest_uses_selected_window_and_stores_it(db, settings):
    st = SourceStats()
    process_items(db, settings, [raw("1", 2), raw("2", 30)], st, NearDupIndex(), now=NOW,
                  window=TimeWindow.from_request(preset="24h"))
    assert st.inserted == 1 and st.stale == 1
    assert db.leads.find_one()["collection_window"] == {"max_age_hours": 24.0}


def test_expiry_uses_the_leads_own_window_not_recency_days(db, settings):
    settings.recency_days = 7
    process_items(db, settings, [raw("1", 24 * 20)], SourceStats(), NearDupIndex(), now=NOW,
                  window=TimeWindow.from_request(preset="30d"))
    assert expire_stale(db, settings, NOW) == 0              # 20 days old, collected for "30 days"
    assert expire_stale(db, settings, NOW + timedelta(days=11)) == 1


# ---- Agent-Reach routes, dates and policy -------------------------------------------------------

def test_twitter_snowflake_decodes_creation_time():
    assert twitter_snowflake_time("https://x.com/elonmusk/status/1585341984679469056") == \
        datetime(2022, 10, 26, 18, 45, 58, 34000, tzinfo=UTC)
    assert twitter_snowflake_time("https://x.com/a/likes") is None


@pytest.mark.parametrize("channel,action,backend,ok", [
    ("reddit", "search", "public-web", True), ("reddit", "search", None, False),
    ("reddit", "subreddit", None, False), ("twitter", "search", "public-web", True),
    ("twitter", "search", "opencli", True), ("twitter", "search", None, False),
    ("twitter", "tweets", "public-web", False), ("facebook", "search", "opencli", False),
    ("linkedin", "jobs", "public-web", False), ("v2ex", "node", None, True),
    ("web", "search", None, True), ("web", "search", "public-web", False), ("youtube", "search", None, False),
])
def test_policy_backend_rules(channel, action, backend, ok):
    if ok:
        check_policy(channel, action, backend)
    else:
        with pytest.raises(PolicyViolation):
            check_policy(channel, action, backend)


def test_v2ex_route_uses_api_creation_time(settings, monkeypatch):
    calls = fake_cli(monkeypatch, {("v2ex", "node", "outsourcing"): {"ok": True, "backend": "v2ex-api", "items": [
        {"title": "[项目外包] 寻找 GIS 团队", "url": "https://www.v2ex.com/t/1", "text": "寻找团队承接平台建设",
         "author": "a", "published_at": "2026-12-11T11:56:11Z"}]}})
    items = list(AgentReachCollector("v", {"channel": "v2ex", "action": "node", "nodes": ["outsourcing"]},
                                     settings).collect())
    assert items[0].date_source == "platform_created" and items[0].posted_at.hour == 11
    assert calls[0][1:4] == ["v2ex", "node", "outsourcing"]


def test_twitter_public_route_passes_backend_and_decodes_dates(settings, monkeypatch):
    url = "https://x.com/founder/status/1866000000000000000"
    calls = fake_cli(monkeypatch, {("twitter", "search", "need a dev"): {"ok": True, "backend": "public-web", "items": [
        {"title": "Need a dev", "url": url, "text": "Looking for a developer to build our app",
         "published_at": "2026-12-12T00:00:00Z"}]}})
    items = list(AgentReachCollector("t", {"channel": "twitter", "action": "search", "backend": "public-web",
                                           "queries": ["need a dev"]}, settings).collect())
    assert "--backend" in calls[0] and calls[0][calls[0].index("--backend") + 1] == "public-web"
    assert items[0].date_source == "platform_id" and items[0].posted_at.year == 2024  # id, not index date


def test_twitter_live_search_uses_opencli_and_selected_dates(settings, monkeypatch):
    url = "https://x.com/i/web/status/1585341984679469056"
    q = "need a dev since:2022-10-26 until:2022-10-27"
    calls = fake_cli(monkeypatch, {("twitter", "search", q): {"ok": True, "backend": "opencli", "items": [
        {"url": url, "text": CLIENT}, {"url": "https://x.com/founder", "text": CLIENT}]}})
    window = TimeWindow.between("2022-10-26T00:00Z", "2022-10-26T23:59Z")
    collector = AgentReachCollector("live", {"channel": "twitter", "backend": "opencli",
                                             "queries": ["need a dev"]}, settings)
    collector.window = window
    items = list(collector.collect())
    assert calls[0][calls[0].index("--backend") + 1] == "opencli"
    assert [(i.url, i.date_source) for i in items] == [(url, "platform_id")]
    assert check_recency(items[0].posted_at, window, date_source=items[0].date_source).valid


def test_linkedin_uses_indexed_activity_posts_never_job_listings(settings, monkeypatch):
    post = "https://pk.linkedin.com/posts/test_project-activity-7528808867112333312-rwu8?trk=search"
    job = "https://www.linkedin.com/jobs/view/4234567890"
    impostor = post.replace("pk.linkedin.com", "linkedin.com.example.org")
    q = "site:linkedin.com/posts/ need a dev in published posts since 2026-11-14"
    calls = fake_cli(monkeypatch, {("web", "search", q): {"ok": True, "backend": "exa", "items": [
        {"url": url, "text": CLIENT, "published_at": "2026-12-11T00:00:00Z"}
        for url in [job, impostor, post]
    ]}})
    collector = AgentReachCollector("linkedin", {"linkedin_posts": True, "read_full": True,
                                                "queries": ["need a dev"]}, settings)
    collector.window = TimeWindow.between("2026-11-14T00:00Z", "2026-12-01T00:00Z", now=NOW)
    items = list(collector.collect())
    assert len(calls) == len(items) == 1
    assert items[0].url == post and items[0].date_source == "platform_id"
    assert items[0].posted_at == datetime(2026, 11, 18, 13, 18, 32, 424000, tzinfo=UTC)


def test_reddit_public_route_never_trusts_index_date_or_reads_reddit(settings, monkeypatch):
    calls = fake_cli(monkeypatch, {("reddit", "search", "q"): {"ok": True, "backend": "public-web", "items": [
        {"title": "[Hiring] dev", "url": "https://www.reddit.com/r/hiring/comments/1x/", "text": "need dev",
         "published_at": "2026-12-12T07:00:00Z"}]}})
    items = list(AgentReachCollector("r", {"channel": "reddit", "action": "search", "backend": "public-web",
                                           "queries": ["q"], "read_full": True}, settings).collect())
    assert items[0].posted_at is None and items[0].extra["index_date"].startswith("2026-12-12")
    assert not any(c[2] == "read" for c in calls)  # platform pages are never fetched


def test_web_read_date_only_trusted_from_jina(settings, monkeypatch):
    url = "https://co.test/rfp"
    fake_cli(monkeypatch, {
        ("web", "search", "q"): {"ok": True, "items": [{"title": "RFP", "url": url, "text": "s"}]},
        ("web", "read", url): {"ok": True, "backend": "exa", "items": [
            {"url": url, "text": "We need an agency to build our portal", "published_at": "2026-12-11"}]}})
    items = list(AgentReachCollector("w", {"queries": ["q"], "read_full": True}, settings).collect())
    assert items[0].posted_at is None and "web read (exa)" in items[0].extra["collected_via"]


def test_agent_reach_pause_stops_remaining_queries(settings, monkeypatch):
    calls = fake_cli(monkeypatch, {("web", "search", "q1"): {"ok": False, "error": {"code": "UPSTREAM_BROKEN",
        "message": "exa is temporarily paused"}, "meta": {"attempts": [{"skipped": True, "retry_after_seconds": 119}]}}})
    with pytest.raises(Exception, match="paused this backend for 119s"):
        list(AgentReachCollector("w", {"queries": ["q1", "q2", "q3"]}, settings).collect())
    assert len(calls) == 1


# ---- catalogue + source selection -----------------------------------------------------------------

FAKE_TEXT = {
    "a": "Our bakery needs a developer to build an online ordering website with payments and delivery slots.",
    "b": "Logistics startup looking for a Python engineer to automate invoice processing from scanned PDFs.",
    "c": "We want to hire a freelancer to create a Power BI dashboard over our sales and inventory database.",
}


class FakeCollector(Collector):
    kind = "fake"
    ran: list = []

    def collect(self) -> Iterable[RawItem]:
        FakeCollector.ran.append(self.name)
        yield RawItem(source=self.name, source_id=f"{self.name}-1", url=f"https://fake.test/{self.name}",
                      title=FAKE_TEXT[self.name][:40], text=FAKE_TEXT[self.name],
                      posted_at=datetime.now(UTC) - timedelta(hours=1), date_source="platform_created")


@pytest.fixture
def fake_sources(tmp_path, settings, monkeypatch):
    f = tmp_path / "sources.yaml"
    f.write_text("""sources:
  - {name: a, kind: fake, enabled: true}
  - {name: b, kind: fake, enabled: false}
  - {name: c, kind: fake, enabled: true}
  - {name: ar_li, kind: agent_reach, enabled: false, options: {channel: linkedin, action: jobs}}
  - {name: rd, kind: reddit_api, enabled: false}
""")
    settings.sources_file = f
    settings.reddit_client_id = ""
    monkeypatch.setitem(KINDS, "fake", FakeCollector)
    FakeCollector.ran = []
    return settings


def test_only_selected_sources_are_built(fake_sources):
    cols, problems = build_collectors_checked(fake_sources, ["b", "nope", "ar_li", "rd"])
    assert [c.name for c in cols] == ["b"]
    assert problems["nope"].startswith("unknown source")
    assert problems["ar_li"].startswith(("blocked", "not_installed"))
    assert problems["rd"].startswith("needs_credentials")


def test_catalogue_reflects_installed_agent_reach(fake_sources, monkeypatch):
    from app.collectors import catalog
    inv = {"installed": True, "path": "/x", "version": "1.6.1", "error": None,
           "channels": {"linkedin": {"actions": [{"name": "jobs", "public_web": ["linkedin.com/jobs/view/"]}]},
                        "youtube": {"level": "default", "actions": []},
                        "newthing": {"level": "experimental", "actions": []}}, "doctor": {}}
    monkeypatch.setattr(catalog, "agent_reach_inventory", lambda s, refresh=False: inv)
    d = catalog.lead_sources(fake_sources)
    st = {e["id"]: e for e in d["sources"]}
    assert st["ar_li"]["status"] == "blocked" and not st["ar_li"]["selectable"]
    assert st["rd"]["status"] == "needs_credentials" and st["a"]["selectable"]
    others = {o["channel"]: o["status"] for o in d["other_agent_reach_channels"]}
    assert others == {"youtube": "not_applicable", "newthing": "unreviewed"}
    inv2 = {**inv, "installed": False}
    monkeypatch.setattr(catalog, "agent_reach_inventory", lambda s, refresh=False: inv2)
    assert {e["id"]: e for e in catalog.lead_sources(fake_sources)["sources"]}["ar_li"]["status"] == "not_installed"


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


def test_x_signin_accepts_local_dashboard_and_rejects_cross_origin(api, monkeypatch):
    calls = []
    monkeypatch.setattr(AgentReachClient, "open_x_login", lambda self: calls.append("opened"))
    path = "/api/lead-sources/x/login"
    assert api.post(path, headers={"Origin": "https://example.org"}).status_code == 403
    with TestClient(api.app, base_url="http://localhost:5173", client=("127.0.0.1", 40000)) as local:
        assert local.post(path).status_code == 403
        assert local.post(path, headers={"Origin": "https://example.org"}).status_code == 403
        response = local.post(path, headers={"Origin": "http://localhost:5173"})
    assert response.json() == {"opened": True}
    assert calls == ["opened"]


def test_pipeline_runs_only_selected_sources_with_window(api, db):
    r = api.post("/api/pipeline/run", json={"sources": ["b", "c"], "window": "6h"})
    assert r.status_code == 200, r.text
    run = api.get(f"/api/runs/{r.json()['run_id']}").json()
    assert run["status"] == "completed" and run["window"] == {"max_age_hours": 6.0}
    assert sorted(FakeCollector.ran) == ["b", "c"]
    assert set(run["collect"]["sources"]) == {"b", "c"} and run["score_totals"]["scored"] == 2
    assert api.get("/api/leads", params={"window": "6h"}).json()["total"] == 2
    assert api.post("/api/pipeline/run", json={"sources": ["zzz"]}).status_code == 400
    assert api.post("/api/pipeline/run", json={"sources": ["a"], "window": "5y"}).status_code == 400
    assert api.post("/api/pipeline/run", json={"sources": []}).status_code == 422


def test_unusable_selected_source_is_reported_not_fatal(api):
    r = api.post("/api/pipeline/run", json={"sources": ["a", "rd"], "window": "24h"}).json()
    assert r["not_ready"] == {"rd": "needs_credentials"}
    run = api.get(f"/api/runs/{r['run_id']}").json()
    assert run["status"] == "completed_with_errors" and "needs_credentials" in run["source_errors"]["rd"]
    assert FakeCollector.ran == ["a"]


def test_leads_list_window_filter(api, db):
    process_items(db, api.app.dependency_overrides[__import__("app.config").config.get_settings](),
                  [raw("1", 2, src="x"), raw("22", 30, src="x"), raw("333", 24 * 5, src="x")],
                  SourceStats(), NearDupIndex(), window=TimeWindow.last_days(30), near_dedup=False)
    count = lambda **p: api.get("/api/leads", params=p).json()["total"]  # noqa: E731
    assert count(window="1h") == 0 and count(window="24h") == 1 and count(window="3d") == 2
    assert count(window="7d") == 3 and count(hours=48) == 2
    start = (NOW - timedelta(hours=40)).isoformat()
    assert count(start=start, end=(NOW - timedelta(hours=10)).isoformat()) == 1
    assert api.get("/api/leads", params={"window": "bad"}).status_code == 400


# ---- deletion ------------------------------------------------------------------------------------

def test_delete_one_lead_and_it_is_not_collected_again(api, db):
    rid = api.post("/api/pipeline/run", json={"sources": ["a"], "window": "24h"}).json()["run_id"]
    lead = db.leads.find_one()
    db.labels_audit.insert_one({"lead_id": lead["_id"], "value": True})
    r = api.delete(f"/api/leads/{lead['_id']}").json()
    assert r == {"ok": True, "deleted": 1, "label_history_deleted": 1}
    assert db.leads.count_documents({}) == 0
    assert api.delete(f"/api/leads/{lead['_id']}").status_code == 404
    assert api.delete("/api/leads/not-an-id").status_code == 404
    api.post("/api/pipeline/run", json={"sources": ["a"], "window": "24h"})
    assert db.leads.count_documents({}) == 0          # tombstone: not re-collected
    assert rid


def test_delete_all_requires_confirmation(api, db):
    api.post("/api/pipeline/run", json={"sources": ["a", "c"], "window": "24h"})
    db.llm_cache.insert_one({"key": "k", "raw": {}})
    db.suppression.insert_one({"key": "keep"})
    assert api.delete("/api/leads").status_code == 400
    assert api.delete("/api/leads", params={"confirm": "yes"}).status_code == 400
    assert db.leads.count_documents({}) == 2
    out = api.delete("/api/leads", params={"confirm": "DELETE_ALL_LEADS"}).json()
    assert out["deleted"]["leads"] == 2 and out["deleted"]["cached_classifications"] == 1
    assert db.leads.count_documents({}) == 0 and db.suppression.count_documents({}) == 1  # unrelated data kept
    assert db.runs.count_documents({}) > 0


# ---- Groq efficiency --------------------------------------------------------------------------------

def lead_doc(text, sid, hours=1):
    return {"title": "", "text": text, "fingerprint": sid, "source": "t", "source_id": sid, "status": "new",
            "score": None, "collected_at": NOW, "posted_at": NOW - timedelta(hours=hours),
            "date_source": "platform_created", "contact": {}, "extra": {}}


def answer(pid, text, intent="looking_to_hire"):
    return {"id": pid, "intent": intent, "lead_type": "project_request", "author_role": "client",
            "is_technical_request": True, "technical_category": "Web Development", "confidence": 0.9,
            "hiring_evidence": text.split(".")[0] + ".", "reasoning": "client",
            "criteria": {"hiring_intent": 28, "service_relevance": 24, "project_specificity": 10,
                         "business_need": 10, "conversion_likelihood": 10}}


@pytest.fixture
def gs(settings):
    settings.groq_api_key, settings.scoring_backend = "gsk_test", "llm"
    settings.groq_batch_size, settings.groq_reasoning_effort = 3, ""
    return settings


def scorer_for(db, s):
    from app.llm.usage import UsageTracker
    t = UsageTracker(db)
    return GroqScorer(s, GroqLLM(s, http_client=httpx.Client(), usage_sink=t.record, budget_used=t.tokens_today))


def usage_reply(body):
    r = groq_reply(body)
    data = r.json()
    data["usage"] = {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200,
                     "prompt_tokens_details": {"cached_tokens": 512}}
    return httpx.Response(200, json=data, headers={"x-ratelimit-remaining-requests": "990",
                                                    "x-ratelimit-remaining-tokens": "7000",
                                                    "x-ratelimit-reset-tokens": "2.5s"})


@respx.mock
def test_batching_prefilter_cache_and_usage(db, gs):
    texts = [f"We need a developer to build our {w} web app. Budget $2k." for w in ("shop", "clinic", "school", "farm")]
    db.leads.insert_many([lead_doc(t, f"c{i}") for i, t in enumerate(texts)] + [lead_doc(SEEKER, "s")])
    route = respx.post(GROQ_URL).mock(side_effect=lambda req: usage_reply({"results": [
        answer(f"P{i + 1}", t) for i, t in enumerate(
            [p.split("text: <<<\n", 1)[1].split("\n>>>", 1)[0]
             for p in json.loads(req.content)["messages"][1]["content"].split("\n\nP")])]}))
    res = score_pending(db, gs, llm=scorer_for(db, gs))
    assert res["prefiltered"] == 1 and res["llm"] == 4 and res["groq_requests"] == 2  # 4 leads, batch of 3
    assert route.call_count == 2
    assert db.leads.count_documents({"status": "qualified"}) == 4
    # re-scoring the same posts: answers come from the cache, no new API call
    res2 = score_pending(db, gs, llm=scorer_for(db, gs), rescore=True)
    assert res2["cache_hits"] == 4 and route.call_count == 2
    u = __import__("app.llm.usage", fromlist=["x"]).usage_summary(db)
    assert u["requests"] == 2 and u["input_tokens"] == 1800 and u["cached_input_tokens"] == 1024
    assert u["leads_from_cache"] == 4 and u["leads_prefiltered"] >= 1
    assert db.llm_usage.find_one()["ratelimit_remaining_tokens"] == 7000


@respx.mock
def test_post_missing_from_batch_is_retried_alone(db, gs):
    db.leads.insert_many([lead_doc("We need someone to build our shop website.", "a"),
                          lead_doc("Looking for a developer to build a dashboard.", "b")])
    route = respx.post(GROQ_URL).mock(side_effect=[
        usage_reply({"results": [answer("P1", "We need someone to build our shop website.")]}),
        usage_reply({"results": [answer("P1", "Looking for a developer to build a dashboard.")]})])
    res = score_pending(db, gs, llm=scorer_for(db, gs))
    assert res["llm"] == 2 and route.call_count == 2 and res["fallbacks"] == 0


@respx.mock
def test_daily_budget_pauses_groq(db, gs):
    gs.groq_daily_token_budget = 1000
    db.llm_usage.insert_one({"at": datetime.now(UTC), "total_tokens": 1500, "ok": True})
    db.leads.insert_one(lead_doc("We need someone to build our shop website.", "a"))
    route = respx.post(GROQ_URL).mock(return_value=usage_reply({"results": []}))
    res = score_pending(db, gs, llm=scorer_for(db, gs))
    assert res["deferred"] == 1 and not route.called
    assert "GROQ_DAILY_TOKEN_BUDGET" in db.runs.find_one({"kind": "score"})["llm_error"]


@respx.mock
def test_invalid_model_and_no_silent_fallback(db, gs):
    respx.post(GROQ_URL).mock(return_value=httpx.Response(404, json={"error": {"message": "model does not exist"}}))
    with pytest.raises(LLMModelNotFound):
        GroqLLM(gs, http_client=httpx.Client()).chat([{"role": "user", "content": "x"}])
    gs.groq_api_key = ""
    with pytest.raises(LLMNotConfigured, match=".env.example is only a template"):
        score_pending(db, gs)
    gs.scoring_backend = "auto"
    db.leads.insert_one(lead_doc("We need someone to build our shop website.", "a"))
    score_pending(db, gs)
    run = db.runs.find_one({"kind": "score"})
    assert "GROQ_API_KEY not set" in run["groq_skipped_reason"]
    assert "GROQ_API_KEY not set" in db.leads.find_one()["score"]["assessment"]["groq_skipped_reason"]


@respx.mock
def test_health_endpoint_makes_a_real_request_and_hides_the_key(api, db, fake_sources):
    fake_sources.groq_api_key = "gsk_SECRETSECRETSECRETSECRET1234"
    route = respx.post(GROQ_URL).mock(return_value=usage_reply({"ok": True}))
    out = api.post("/api/llm/health").json()
    assert route.called and out["ok"] is True and out["total_tokens"] == 1200 and out["status_code"] == 200
    assert "SECRET" not in json.dumps(out)
    route.mock(return_value=httpx.Response(401, json={"error": {"message": "Invalid API Key gsk_SECRETSECRETSECRET"}}))
    bad = api.post("/api/llm/health").json()
    assert bad["ok"] is False and bad["error_type"] == "LLMAuthError" and "SECRET" not in json.dumps(bad)
    u = api.get("/api/llm/usage").json()
    assert u["requests"] == 2 and u["failed_requests"] == 1


def test_env_diagnostics_detects_key_in_env_example(tmp_path, monkeypatch, settings):
    import app.config as cfg
    monkeypatch.setattr(cfg, "BACKEND_DIR", tmp_path)
    (tmp_path / ".env.example").write_text("GROQ_API_KEY=gsk_abcdefghijklmnopqrstuvwxyz123456\n")
    d = cfg.env_diagnostics(settings)
    assert not d["env_file_exists"] and not d["groq_key_loaded"]
    assert any(".env.example" in w for w in d["warnings"])
    assert "gsk_abc" not in json.dumps(d)
