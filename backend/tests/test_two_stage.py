"""Two-stage pipeline: heuristic screening (stage 1) gates Groq (stage 2)."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.llm import GroqLLM
from app.models import RawItem
from app.pipeline.dedup import NearDupIndex
from app.pipeline.ingest import SourceStats, process_items
from app.pipeline.linkedin_text import split_linkedin_text
from app.pipeline.recency import TimeWindow
from app.scoring.heuristic import screen
from app.scoring.llm import GroqScorer, clean_for_llm
from app.scoring.screening import effective_threshold, set_threshold
from app.scoring.service import score_pending
from tests.conftest import GROQ_URL, groq_reply

NOW = datetime.now(timezone.utc)
LI = {"source": "ar_linkedin_posts", "extra": {"platform": "linkedin"}}


def s1(text, threshold=35, **kw):
    return screen({"title": "", "text": text, **LI, **kw}, threshold)


# ---- stage 1 classification (examples modelled on real LinkedIn posts) -----------------------

@pytest.mark.parametrize("text", [
    "I'm looking for an experienced developer or development agency to build a mobile application for iOS and Android.",
    "Hiring: freelance no-code/app developer. I'm building a simple mobile-friendly app and need someone to help me "
    "build the first version. Project-based, milestone payments. Budget: ₹10,000-20,000.",
    "Can anyone recommend a good agency? We need a website for our bakery with online ordering.",
    "Planning to build a marketplace app for local tutors - would love quotes for the project.",
    "We need someone to create a Power BI dashboard for our sales team. Paid project, 3 weeks.",
    "Looking for a tech partner to automate our invoicing with Python.",
])
def test_genuine_requests_pass_including_different_wording(text):
    r = s1(text)
    assert r["passed"] and r["classification"] == "potential_client", r


@pytest.mark.parametrize("text,cls", [
    ("Looking for US companies with a software or AI project. I can help with AI automation, custom SaaS and MVP "
     "development. Book a free consultation.", "job_seeker"),
    ("I'm opening my calendar for a small number of paid AI engineering and automation projects.", "job_seeker"),
    ("We offer white-label AI automation for agencies: resell our voice agents under your brand.", "job_seeker"),
    ("#OpenToWork Python developer with 4 years of experience, looking for new opportunities.", "job_seeker"),
    ("We're hiring a Senior Data Engineer (full-time, hybrid). Apply now, notice period max 30 days.", "employment_ad"),
    ("AI agents are changing everything. Here are 5 lessons from building them this year. What do you think?",
     "discussion"),
    ("Happy Diwali to everyone in my network!", "irrelevant"),
])
def test_non_clients_are_filtered(text, cls):
    r = s1(text)
    assert not r["passed"] and r["classification"] == cls, r


def test_white_label_with_a_hiring_request_goes_to_groq():
    """Real LinkedIn case: a consultant looking for a white-label delivery partner is a buyer;
    an agency offering white-label services is a seller. Rules cannot tell - Groq decides."""
    r = s1("Looking for a solid IT / Tech Agency for a long-term collaboration. My clients need AI automations; "
           "I need a reliable back-end tech partner for white-label delivery.")
    assert r["passed"] and "partner_ambiguous" in r["signals"]


def test_technical_keywords_alone_do_not_score_high():
    r = s1("AI, machine learning, Python, React, Flutter, Power BI, automation, SaaS, cloud, dashboards, "
           "data science and web development are the skills of 2027.")
    assert r["score"] <= 10 and not r["passed"]


def test_threshold_decides_and_reasons_are_given():
    text = "Can anyone recommend a good agency? We need a website for our bakery."
    hi, lo = s1(text, threshold=90), s1(text, threshold=20)
    assert not hi["passed"] and lo["passed"] and hi["score"] == lo["score"]
    assert hi["explanation"].startswith("Filtered: heuristic score") and any("project request" in x for x in lo["reasons"])


def test_non_english_and_v2ex_rules():
    assert s1("我们需要开发一个小程序", source="other", extra={})["passed"]          # cannot judge -> Groq decides
    v2 = {"source": "ar_v2ex_outsourcing", "extra": {"platform": "v2ex"}}
    assert screen({"title": "[项目外包] 寻找专业 GIS 团队", "text": "预算充足，寻找团队承接平台建设", **v2}, 35)["passed"]
    r = screen({"title": "[个人接单] AI 自动化 / 网站及软件定制开发", "text": "小需求也接", **v2}, 35)
    assert not r["passed"] and r["classification"] == "job_seeker"


# ---- LinkedIn normalization ----------------------------------------------------------------

RAW_LI = ("# 🚀 Hiring: freelance no-code/app developer | Kumari Harshita · LinkedIn · 2026-11-09T00:00:00+00:00\n\n"
          "**Kumari Harshita**: Transitioning to Business Analytics | Open to Fresher Roles & Internships.\n\n---\n\n"
          "🚀 Hiring: freelance no-code/app developer\n\nI'm building a simple mobile-friendly app and need someone to "
          "help me build the first version.\n\n📌 Project-based, milestone payments\n📌 Budget: ₹10,000-20,000\n\n---")


def test_linkedin_split_keeps_post_and_moves_headline_to_metadata():
    body, headline, author = split_linkedin_text(RAW_LI)
    assert author == "Kumari Harshita" and headline.startswith("Transitioning")
    assert body.startswith("🚀 Hiring: freelance") and "Open to Fresher" not in body and not body.endswith("---")


def test_ingest_screens_linkedin_post_without_its_headline(db, settings):
    url = f"https://www.linkedin.com/posts/k_hiring-activity-{int(NOW.timestamp() * 1000) << 22}-x"
    raw = RawItem(source="ar_linkedin_posts", source_id=url, url=url,
                  title="🚀 Hiring: freelance no-code/app developer | Kumari Harshita", text=RAW_LI,
                  posted_at=NOW - timedelta(hours=3), date_source="platform_id")
    st = SourceStats()
    process_items(db, settings, [raw], st, NearDupIndex(), window=TimeWindow.last_days(7))
    lead = db.leads.find_one()
    assert lead["extra"]["author_headline"].startswith("Transitioning") and "Open to Fresher" not in lead["text"]
    assert lead["title"] == "🚀 Hiring: freelance no-code/app developer"
    assert lead["heuristic"]["passed"] and lead["ai_status"] == "pending" and st.heuristic_passed == 1


def test_clean_for_llm_drops_links_and_hashtag_blocks():
    assert clean_for_llm("Need a dev   https://x.co/a\n\n\n#ai #automation #startup\nBudget 2k") == "Need a dev \n Budget 2k"


# ---- stage 2: only eligible posts reach Groq -------------------------------------------------

def _lead(text, sid, **extra):
    return {"title": "", "text": text, "fingerprint": sid, "source": "ar_linkedin_posts", "source_id": sid,
            "url": f"https://www.linkedin.com/posts/{sid}", "status": "new", "score": None, "collected_at": NOW,
            "posted_at": NOW - timedelta(hours=2), "date_source": "platform_id", "contact": {},
            "extra": {"platform": "linkedin", **extra}}


def _answer(req):
    body = json.loads(req.content)["messages"][1]["content"]
    posts = [p.split("text: <<<\n", 1)[1].split("\n>>>", 1)[0] for p in body.split("\n\nP")]
    return groq_reply({"results": [{"id": f"P{i + 1}", "intent": "looking_to_hire", "lead_type": "project_request",
                                    "is_technical_request": True, "technical_category": "Web Development",
                                    "confidence": 0.9, "hiring_evidence": t.split(".")[0] + ".", "reasoning": "client",
                                    "criteria": {"hiring_intent": 28, "service_relevance": 24, "project_specificity": 8,
                                                 "business_need": 8, "conversion_likelihood": 8}}
                                   for i, t in enumerate(posts)]})


@pytest.fixture
def gs(settings):
    settings.groq_api_key, settings.scoring_backend = "gsk_test", "llm"
    settings.groq_batch_size, settings.groq_reasoning_effort = 5, ""
    return settings


CLIENT = "We need a developer to build an online booking web app for our clinic. Budget $3k, 6 weeks."
WEAK = "Thinking about our new website. Any recommendations for a reliable agency?"   # weak request, ~30-35
SELLER = "I'm opening my calendar for a small number of paid AI engineering and automation projects."
NEWS = "AI agents are changing everything. Here are 5 lessons from building them. What do you think?"


@respx.mock
def test_filtered_posts_never_reach_groq_and_are_kept(db, gs):
    db.leads.insert_many([_lead(CLIENT, "c"), _lead(SELLER, "s"), _lead(NEWS, "n")])
    route = respx.post(GROQ_URL).mock(side_effect=_answer)
    res = score_pending(db, gs, llm=GroqScorer(gs, GroqLLM(gs, http_client=httpx.Client())))
    sent = json.loads(route.calls[0].request.content)["messages"][1]["content"]
    assert route.call_count == 1 and "booking web app" in sent and "calendar" not in sent and "lessons" not in sent
    assert (res["heuristic_evaluated"], res["prefiltered"], res["eligible"], res["llm"]) == (3, 2, 1, 1)
    filtered = db.leads.find_one({"source_id": "s"})
    assert filtered["ai_status"] == "filtered" and filtered["score"]["backend"] == "heuristic-filter"
    assert filtered["heuristic"]["classification"] == "job_seeker"      # stored for review, not discarded
    assert db.leads.find_one({"source_id": "c"})["ai_status"] == "analyzed"


@respx.mock
def test_lowering_the_threshold_reopens_filtered_posts(db, gs):
    db.leads.insert_one(_lead(WEAK, "w"))
    route = respx.post(GROQ_URL).mock(side_effect=_answer)
    scorer = GroqScorer(gs, GroqLLM(gs, http_client=httpx.Client()))
    set_threshold(db, 90)
    score_pending(db, gs, llm=scorer)
    assert route.call_count == 0 and db.leads.find_one()["ai_status"] == "filtered"
    score = db.leads.find_one()["heuristic"]["score"]
    set_threshold(db, max(0, score - 5))                                  # lower it below this post's score
    res = score_pending(db, gs, llm=scorer)                              # plain "Score new"
    assert route.call_count == 1 and res["llm"] == 1 and db.leads.find_one()["ai_status"] == "analyzed"
    assert effective_threshold(db, gs) == score - 5
    set_threshold(db, None)
    assert effective_threshold(db, gs) == gs.heuristic_min_score


@respx.mock
def test_cache_and_duplicates_do_not_spend_credits(db, gs):
    db.leads.insert_many([_lead(CLIENT, "a")])
    route = respx.post(GROQ_URL).mock(side_effect=_answer)
    scorer = GroqScorer(gs, GroqLLM(gs, http_client=httpx.Client()))
    score_pending(db, gs, llm=scorer)
    res = score_pending(db, gs, llm=scorer, rescore=True)                # re-run: served from the cache
    assert route.call_count == 1 and res["cache_hits"] == 1
    db.leads.insert_one(_lead(CLIENT, "b"))                               # same text, other source id
    res = score_pending(db, gs, llm=scorer)
    assert route.call_count == 1 and res["cache_hits"] == 1              # identical post: no new request


# ---- API: post-score gate, stage filters, threshold ---------------------------------------------

@pytest.fixture
def api(db, gs):
    from app.config import get_settings
    from app.db import get_db
    from app.main import app
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: gs
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_post_score_respects_the_gate_unless_forced(api, db):
    db.leads.insert_one(_lead(SELLER, "s"))
    lid = str(db.leads.find_one()["_id"])
    with respx.mock:
        route = respx.post(GROQ_URL).mock(return_value=groq_reply({"category": "job_seeker", "factors": {},
                                                                    "explanation": "seller"}))
        r = api.post(f"/api/leads/{lid}/post-score").json()
        assert r["skipped"] is True and "Score anyway" in r["reason"] and not route.called
        r2 = api.post(f"/api/leads/{lid}/post-score", params={"force": True}).json()
        assert route.called and r2["post_score"]["category"] == "job_seeker"


@respx.mock
def test_stage_filters_and_threshold_api(api, db, gs):
    db.leads.insert_many([_lead(CLIENT, "c"), _lead(SELLER, "s"), _lead(WEAK, "w")])
    respx.post(GROQ_URL).mock(side_effect=_answer)
    score_pending(db, gs, llm=GroqScorer(gs, GroqLLM(gs, http_client=httpx.Client())))
    ids = lambda st: sorted(i["source_id"] for i in api.get("/api/leads", params={"stage": st, "window": "7d"}).json()["items"])  # noqa: E731
    assert ids("sent") == ids("passed") == ["c", "w"]       # every post that passed was analyzed by Groq
    assert "s" in ids("filtered") and "s" in ids("not_clients") and "c" in ids("clients")
    order = [i["source_id"] for i in api.get("/api/leads", params={"sort": "heuristic", "window": "7d"}).json()["items"]]
    assert order[0] == "c" and order[-1] == "s"
    h = api.get("/api/settings/heuristic", params={"preview": 0}).json()
    assert h["min_score"] == gs.heuristic_min_score and h["posts_with_heuristic"] == 3
    assert h["preview"]["would_pass"] >= h["would_pass_now"]
    assert api.put("/api/settings/heuristic", json={"min_score": 150}).status_code == 400
    saved = api.put("/api/settings/heuristic", json={"min_score": 60}).json()
    assert saved["min_score"] == 60 and saved["source"] == "dashboard"
    assert api.put("/api/settings/heuristic", json={"min_score": None}).json()["source"].startswith("env")
    assert api.get("/api/leads", params={"stage": "bogus"}).status_code == 422
