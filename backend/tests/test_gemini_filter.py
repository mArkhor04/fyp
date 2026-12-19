"""Gemini buyer filter: rule pre-filter + Gemini structured classification, before Groq.

The real google-genai SDK is used; only its HTTP traffic is mocked (respx)."""

import json

import httpx
import pytest
import respx
from google import genai
from google.genai import types

from app.llm import GroqLLM
from app.llm.usage import usage_summary
from app.scoring.gemini_filter import (PROPERTY_ORDER, SAMPLE_POSTS, SYSTEM_INSTRUCTION, GeminiClassifier,
                                       LeadClassification, passes_prefilter, prefilter_reason)
from app.scoring.llm import GroqScorer
from app.scoring.service import score_pending
from tests.conftest import GROQ_URL
from tests.test_two_stage import _answer, _lead

GEMINI = respx.route(host="generativelanguage.googleapis.com", method="POST", path__regex=r":generateContent$")


def gemini_reply(obj, status=200, tokens=(40, 30)):
    if status != 200:
        return httpx.Response(status, json={"error": {"code": status, "message": f"error {status}",
                                                      "status": "RESOURCE_EXHAUSTED" if status == 429 else "X",
                                                      "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                                                   "retryDelay": "3s"}]}})
    text = obj if isinstance(obj, str) else json.dumps(obj)
    return httpx.Response(200, json={
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": tokens[0], "candidatesTokenCount": tokens[1],
                          "totalTokenCount": sum(tokens)}})


def verdict(qualified, role="buyer", engagement="freelance_project", service="web app", conf=0.9):
    return {"reasoning": "test", "poster_role": role, "engagement_type": engagement, "service_needed": service,
            "contact_method": "DM", "confidence_score": conf, "is_qualified_lead": qualified}


def post_of(req) -> str:
    return json.loads(req.content)["contents"][0]["parts"][0]["text"]


@pytest.fixture
def gsettings(settings):
    settings.gemini_api_key, settings.gemini_backoff_seconds = "test-gemini-key", 0.01
    settings.gemini_max_retries, settings.gemini_max_workers = 2, 5
    return settings


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def clf(gsettings, sleeps):
    client = genai.Client(api_key="test-gemini-key", http_options=types.HttpOptions(httpx_client=httpx.Client()))
    return GeminiClassifier(gsettings, client=client, sleep=sleeps.append)


# ---- stage 1: rule pre-filter ----------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "#OpenToWork full-stack developer, hiring managers please reach out to me for new roles!",
    "Available for hire: React developer with 5 years of experience. Looking for clients.",
    "I'm AVAILABLE FOR PROJECTS this month - need a website? DM me if you need help.",
    "Looking for my next role in product design. Hiring managers, let's connect.",
    "Agency owner here. Check out my portfolio - we build apps for startups who need a fast MVP.",
])
def test_prefilter_rejects_seller_phrases_case_insensitively(text):
    assert passes_prefilter(text) is False and prefilter_reason(text).startswith("seller")


@pytest.mark.parametrize("text", [
    "We are looking for a freelance designer to redo our restaurant's menu and logo.",
    "Seeking contractors for a 3-month data migration project, remote is fine.",
    "Please send a QUOTE for a Shopify store with 50 products, budget is flexible.",
    "Our startup needs a mobile app. Any agency recommendations? Need a quick turnaround.",
])
def test_prefilter_passes_buyer_signals(text):
    assert passes_prefilter(text) is True and prefilter_reason(text) is None


def test_seller_phrases_match_whole_words_only():
    """Real LinkedIn buyer post: "open to working with" is not "open to work"."""
    buyer = "I'm looking for a mobile app developer, someone patient and open to working with an early-stage founder."
    assert passes_prefilter(buyer)
    assert not passes_prefilter("Looking for clients! I am open   to work on new projects this month.")


def test_prefilter_needs_a_signal_and_more_than_40_chars():
    assert passes_prefilter("Hiring a dev.") is False                                  # signal, too short
    assert "too short" in prefilter_reason("Hiring a dev.")
    assert passes_prefilter("Great insights on the future of AI in healthcare this week!") is False
    assert "no buyer" in prefilter_reason("Great insights on the future of AI in healthcare this week!")
    assert passes_prefilter("") is False and passes_prefilter(None) is False


def test_sample_posts_prefilter():
    assert passes_prefilter(SAMPLE_POSTS["genuine freelance buyer"])
    assert not passes_prefilter(SAMPLE_POSTS["freelancer pitching themselves"])
    assert passes_prefilter(SAMPLE_POSTS["full-time job post"])     # "hiring" - Gemini must reject it


# ---- stage 2: Gemini request, parsing, retries, fallback ------------------------------------

def test_schema_field_order_matches_the_spec():
    assert PROPERTY_ORDER == ["reasoning", "poster_role", "engagement_type", "service_needed",
                              "contact_method", "confidence_score", "is_qualified_lead"]
    assert list(LeadClassification.model_fields) == PROPERTY_ORDER
    with pytest.raises(Exception):
        LeadClassification(**{**verdict(True), "confidence_score": 1.5})
    with pytest.raises(Exception):
        LeadClassification(**{**verdict(True), "poster_role": "recruiter"})


@respx.mock
def test_request_config_and_parsing(clf):
    route = GEMINI.mock(return_value=gemini_reply(verdict(True)))
    r = clf.classify(SAMPLE_POSTS["genuine freelance buyer"])
    assert r.ok and r.classification.is_qualified_lead and r.classification.poster_role == "buyer"
    assert r.total_tokens == 70 and r.attempts == 1
    req = route.calls[0].request
    assert "gemini-2.5-flash" in str(req.url) and req.headers["x-goog-api-key"] == "test-gemini-key"
    body = json.loads(req.content)
    cfg = body["generationConfig"]
    assert cfg["temperature"] == 0.1 and cfg["responseMimeType"] == "application/json"
    schema = cfg["responseSchema"]   # the SDK sends the key as property_ordering (proto JSON accepts both)
    assert (schema.get("propertyOrdering") or schema.get("property_ordering")) == PROPERTY_ORDER
    assert set(cfg["responseSchema"]["required"]) == set(PROPERTY_ORDER)
    assert cfg["responseSchema"]["properties"]["poster_role"]["enum"] == ["buyer", "seller", "other"]
    assert cfg["responseSchema"]["properties"]["service_needed"]["nullable"] is True
    assert body["systemInstruction"]["parts"][0]["text"] == SYSTEM_INSTRUCTION
    assert post_of(req) == SAMPLE_POSTS["genuine freelance buyer"]


@respx.mock
def test_429_is_retried_with_exponential_backoff(clf, sleeps):
    route = GEMINI.mock(side_effect=[gemini_reply(None, 429), gemini_reply(None, 429), gemini_reply(verdict(False))])
    r = clf.classify("We are looking for a freelance designer for a logo project.")
    assert r.ok and r.attempts == 3 and route.call_count == 3
    assert len(sleeps) == 2 and all(s >= 3.0 for s in sleeps)          # honours RetryInfo retryDelay "3s"


@respx.mock
def test_backoff_grows_exponentially_without_a_server_hint(clf, sleeps, gsettings):
    gsettings.gemini_backoff_seconds = 1.0
    GEMINI.mock(side_effect=[httpx.Response(503, json={"error": {"code": 503, "message": "busy"}}),
                             httpx.Response(503, json={"error": {"code": 503, "message": "busy"}}),
                             gemini_reply(verdict(True))])
    assert clf.classify("We need a developer for a booking app, budget 2k.").ok
    assert 1.0 <= sleeps[0] < 1.3 and 2.0 <= sleeps[1] < 2.6


@respx.mock
def test_persistent_failure_returns_fallback_not_an_exception(clf):
    GEMINI.mock(return_value=gemini_reply(None, 429))
    r = clf.classify("We need a developer for a booking app, budget 2k.")
    assert not r.ok and r.attempts == 3 and "429" in r.error
    assert r.classification.is_qualified_lead is False and r.classification.confidence_score == 0.0


@respx.mock
def test_invalid_json_is_retried_once_then_falls_back(clf):
    route = GEMINI.mock(return_value=gemini_reply("not json at all"))
    r = clf.classify("We need a developer for a booking app, budget 2k.")
    assert not r.ok and route.call_count == 2 and "invalid structured output" in r.error
    assert r.classification.is_qualified_lead is False


@respx.mock
def test_400_is_not_retried(clf, sleeps):
    route = GEMINI.mock(return_value=httpx.Response(400, json={"error": {"code": 400, "message": "bad key"}}))
    r = clf.classify("We need a developer for a booking app, budget 2k.")
    assert not r.ok and route.call_count == 1 and not sleeps


@respx.mock
def test_classify_many_keeps_order_and_caps_concurrency(clf, gsettings):
    import threading
    import time
    live, peak, lock = [0], [0], threading.Lock()

    def answer(req):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.02)
        with lock:
            live[0] -= 1
        return gemini_reply(verdict("buyer #" in post_of(req)))

    GEMINI.mock(side_effect=answer)
    posts = [f"buyer #{i} needs a web app" if i % 2 else f"other {i}" for i in range(12)]
    out = clf.classify_many(posts)
    assert [r.classification.is_qualified_lead for r in out] == [bool(i % 2) for i in range(12)]
    assert 1 < peak[0] <= gsettings.gemini_max_workers == 5


def test_api_key_never_appears_in_results_or_usage(clf):
    rows = []
    clf.usage_sink = rows.append
    with respx.mock:
        GEMINI.mock(return_value=gemini_reply(None, 429))
        r = clf.classify("We need a developer for a booking app, budget 2k.")
    assert "test-gemini-key" not in json.dumps([r.error, rows], default=str)


# ---- pipeline: heuristic gate -> rule pre-filter -> Gemini -> Groq ---------------------------

BUYER = "We need a developer to build an online booking web app for our clinic. Budget $3k, 6 weeks."
JOB = ("Looking for a web developer to build and maintain our clinic booking apps as a permanent member of "
       "our team.")              # passes the heuristic (reads like a request); Gemini sees a full-time job
SELLER = ("Need a booking web app for your clinic? DM me if you need a fast MVP - I build them in 6 weeks "
          "for a $3k budget.")                       # caught by the heuristic gate (stage 1), never by Gemini
NOSIGNAL = "Can anyone recommend someone to build our clinic booking web app? Paying $3k, 6 weeks."
# ^ passes the heuristic, but has none of the rule pre-filter's buyer keywords -> rule-rejected


@pytest.fixture
def ps(gsettings):
    gsettings.groq_api_key, gsettings.scoring_backend = "gsk_test", "llm"
    gsettings.groq_batch_size, gsettings.groq_reasoning_effort = 5, ""
    gsettings.heuristic_min_score = 0          # let every post past the heuristic gate: Gemini decides here
    return gsettings


def _gemini_answer(req):
    t = post_of(req)
    if "permanent member" in t:
        return gemini_reply(verdict(False, "buyer", "full_time_job", None, 0.95))
    return gemini_reply(verdict(True))


def _run(db, ps, clf):
    return score_pending(db, ps, llm=GroqScorer(ps, GroqLLM(ps, http_client=httpx.Client())), gemini=clf)


@respx.mock
def test_only_gemini_qualified_posts_reach_groq(db, ps, clf):
    db.leads.insert_many([_lead(BUYER, "b"), _lead(JOB, "j"), _lead(SELLER, "s"), _lead(NOSIGNAL, "n")])
    gem = GEMINI.mock(side_effect=_gemini_answer)
    groq = respx.post(GROQ_URL).mock(side_effect=_answer)
    res = _run(db, ps, clf)
    assert sorted(post_of(c.request) for c in gem.calls) == sorted([BUYER, JOB])
    groq_text = "".join(json.loads(c.request.content)["messages"][1]["content"] for c in groq.calls)
    assert "booking web app for our clinic" in groq_text and "permanent member" not in groq_text
    assert "DM me" not in groq_text and "Can anyone recommend" not in groq_text
    assert (res["prefiltered"], res["gemini_prefiltered"], res["gemini_rejected"], res["gemini_qualified"],
            res["llm"]) == (1, 1, 1, 1, 1)
    b, j, s, n = (db.leads.find_one({"source_id": k}) for k in "bjsn")
    assert b["ai_status"] == "analyzed" and b["gemini"]["is_qualified_lead"] is True
    assert j["ai_status"] == "gemini_rejected" and j["score"]["backend"] == "gemini"
    assert j["gemini"]["engagement_type"] == "full_time_job" and j["score"]["assessment"]["decision"] == "rejected"
    assert s["ai_status"] == "filtered" and "gemini" not in s           # heuristic stays a separate measure
    assert n["ai_status"] == "prefilter_rejected" and "no buyer" in n["gemini"]["prefilter"]


@respx.mock
def test_gemini_cache_prevents_repeat_calls(db, ps, clf):
    db.leads.insert_one(_lead(BUYER, "a"))
    gem = GEMINI.mock(side_effect=_gemini_answer)
    respx.post(GROQ_URL).mock(side_effect=_answer)
    _run(db, ps, clf)
    db.llm_cache.delete_many({})                         # force the post past the Groq cache
    db.leads.insert_one(_lead(BUYER, "b"))               # same text, new lead
    res = _run(db, ps, clf)
    assert gem.call_count == 1 and res["gemini_cached"] == 1 and res["gemini_qualified"] == 1


@respx.mock
def test_gemini_failure_defers_the_post_instead_of_rejecting_it(db, ps, clf):
    db.leads.insert_one(_lead(BUYER, "a"))
    GEMINI.mock(return_value=gemini_reply(None, 429))
    groq = respx.post(GROQ_URL).mock(side_effect=_answer)
    res = _run(db, ps, clf)
    lead = db.leads.find_one()
    assert not groq.called and res["gemini_failed"] == 1 and res["deferred"] == 1
    assert lead["ai_status"] == "pending" and lead["score"] is None and "429" in lead["gemini"]["error"]
    GEMINI.mock(side_effect=_gemini_answer)                                  # quota back: retried next run
    res = _run(db, ps, clf)
    assert groq.called and db.leads.find_one()["ai_status"] == "analyzed"


@respx.mock
def test_outage_stops_after_one_failed_chunk(db, ps, clf):
    ps.gemini_max_workers, ps.gemini_max_retries = 1, 0
    db.leads.insert_many([_lead(f"{BUYER} Ref {i}.", f"x{i}") for i in range(6)])
    gem = GEMINI.mock(return_value=httpx.Response(503, json={"error": {"code": 503, "message": "down"}}))
    res = _run(db, ps, clf)
    assert gem.call_count == 2 and res["gemini_failed"] == 6                # chunk of 2, then stop
    assert db.leads.count_documents({"ai_status": "pending", "score": None}) == 6


@respx.mock
def test_without_a_key_the_stage_is_skipped_with_a_warning(db, ps):
    ps.gemini_api_key = ""
    rid = db.runs.insert_one({"kind": "score", "events": []}).inserted_id
    db.leads.insert_one(_lead(BUYER, "a"))
    gem = GEMINI.mock(side_effect=_gemini_answer)
    groq = respx.post(GROQ_URL).mock(side_effect=_answer)
    score_pending(db, ps, llm=GroqScorer(ps, GroqLLM(ps, http_client=httpx.Client())), run_id=rid)
    ev = db.runs.find_one({"_id": rid})["events"]
    assert not gem.called and groq.called
    assert any(e["stage"] == "gemini" and e["level"] == "warning" and "GEMINI_API_KEY" in e["message"] for e in ev)


@respx.mock
def test_usage_summary_separates_gemini_from_groq(db, ps, gsettings):
    from app.llm.usage import UsageTracker
    client = genai.Client(api_key="k", http_options=types.HttpOptions(httpx_client=httpx.Client()))
    tracker = UsageTracker(db)
    clf = GeminiClassifier(ps, client=client, usage_sink=tracker.record, sleep=lambda s: None)
    db.leads.insert_many([_lead(BUYER, "b"), _lead(JOB, "j")])
    GEMINI.mock(side_effect=_gemini_answer)
    respx.post(GROQ_URL).mock(side_effect=_answer)
    scorer = GroqScorer(ps, GroqLLM(ps, http_client=httpx.Client(), usage_sink=tracker.record,
                                    budget_used=tracker.tokens_today))
    score_pending(db, ps, llm=scorer, gemini=clf)
    u = usage_summary(db)
    assert u["gemini"]["requests"] == 2 and u["gemini"]["total_tokens"] == 140
    assert u["gemini"]["qualified"] == 1 and u["gemini"]["not_qualified"] == 1
    assert u["requests"] == 1                                    # Groq request count excludes Gemini calls
    assert tracker.tokens_today() == u["total_tokens"]           # Groq daily budget ignores Gemini tokens


# ---- API ----------------------------------------------------------------------------------------

@pytest.fixture
def api(db, ps):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.db import get_db
    from app.main import app
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: ps
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@respx.mock
def test_api_stage_filters_post_score_gate_and_status(api, db, ps, clf):
    db.leads.insert_many([_lead(BUYER, "b"), _lead(JOB, "j"), _lead(NOSIGNAL, "s")])
    GEMINI.mock(side_effect=_gemini_answer)
    groq = respx.post(GROQ_URL).mock(side_effect=_answer)
    _run(db, ps, clf)
    ids = lambda st: [i["source_id"] for i in api.get("/api/leads", params={"stage": st, "window": "7d"}).json()["items"]]  # noqa: E731
    assert ids("rule_rejected") == ["s"] and ids("gemini_rejected") == ["j"] and ids("gemini_qualified") == ["b"]
    jid = str(db.leads.find_one({"source_id": "j"})["_id"])
    before = groq.call_count
    r = api.post(f"/api/leads/{jid}/post-score").json()
    assert r["skipped"] and "Gemini" in r["reason"] and groq.call_count == before
    st = api.get("/api/llm/gemini/status").json()
    assert st == {**st, "configured": True, "model": "gemini-2.5-flash", "max_workers": 5}
    assert "test-gemini-key" not in json.dumps(st)


def test_gemini_health_without_key(api, ps):
    ps.gemini_api_key = ""
    r = api.post("/api/llm/gemini/health").json()
    assert r["ok"] is False and "GEMINI_API_KEY" in r["error"]
