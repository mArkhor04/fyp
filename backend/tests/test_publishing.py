"""Content generation and the distribution integrations (all HTTP mocked)."""

import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.content.generator import ContentGenerator, enforce_limits, fit_x, x_weighted_length
from app.llm import GroqLLM
from app.publishing.base import ContentItem, PublishStatus
from app.publishing.facebook import FacebookPublisher, appsecret_proof
from app.publishing.google_indexing import (INDEXING_URL, INSPECT_URL, GoogleIndexingPublisher,
                                            structured_data_types)
from app.publishing.service import build_publishers, complete_manual, distribute
from app.publishing.x_twitter import XPublisher, oauth1_header
from tests.conftest import GROQ_URL, groq_reply

X = "https://api.x.com"
FB = "https://graph.facebook.com/v26.0"


@pytest.fixture
def live(settings):
    s = settings
    s.publish_dry_run = False
    s.x_enabled, s.x_oauth2_user_token = True, "x-user-token"
    s.facebook_enabled, s.facebook_page_id, s.facebook_page_access_token = True, "123", "page-token"
    s.google_enabled, s.google_service_account_file = True, "/nonexistent/key.json"
    s.google_search_console_site, s.google_sitemap_url = "sc-domain:agency.test", "https://agency.test/sitemap.xml"
    return s


def item(**kw):
    base = dict(id="c1", title="We build AI dashboards", body="Long body text about our dashboard service.",
                url="https://agency.test/blog/ai-dashboards")
    base.update(kw)
    return ContentItem(**base)


def google(settings, http=None):
    return GoogleIndexingPublisher(settings, http or httpx.Client(), token_provider=lambda scopes: "g-token")


# --- X ------------------------------------------------------------------------------------

def test_oauth1_signature_matches_published_test_vector():
    """Known-answer test from X's 'Creating a signature' documentation."""
    h = oauth1_header(
        "POST", "https://api.twitter.com/1.1/statuses/update.json?include_entities=true",
        "xvz1evFS4wEEPTGEFPHBog", "kAcSOqF21Fu85e7zjz7ZN2U4ZRhfV3WpwPAoE3Z7kBw",
        "370773112-GmHxMAgYyLbNEtIKZeRNFsMKPR9EyMZeS9weJAEb", "LswwdoUaIvS8ltyTt5jkRh4J50vUPVVHtR2YPi5kE",
        params={"status": "Hello Ladies + Gentlemen, a signed OAuth request!"},
        nonce="kYjzVBB8Y0ZFabxSWbWovY3uYSQ2pTgmZeNu2VS4cg", timestamp="1318622958")
    assert 'oauth_signature="hCtSmYh%2BiHYCEqBWrE7C7hYmtUk%3D"' in h


def test_x_length_rules():
    url = "https://agency.test/" + "a" * 200
    assert x_weighted_length(f"hi {url}") == 3 + 23
    long = "word " * 100
    out = fit_x(long, url)
    assert x_weighted_length(out) <= 280 and out.endswith(url) and "…" in out


@respx.mock
def test_x_publish_text_and_image(live):
    respx.get("https://cdn.test/a.png").mock(return_value=httpx.Response(
        200, content=b"\x89PNG...", headers={"content-type": "image/png"}))
    up = respx.post(f"{X}/2/media/upload").mock(return_value=httpx.Response(200, json={"data": {"id": "m1"}}))
    tw = respx.post(f"{X}/2/tweets").mock(return_value=httpx.Response(201, json={"data": {"id": "99", "text": "t"}}))
    p = XPublisher(live, httpx.Client())
    it = item(media_urls=["https://cdn.test/a.png"])
    res = p.send(it, p.prepare(it))
    body = json.loads(tw.calls[0].request.content)
    assert res.status == "published" and res.external_url == "https://x.com/i/web/status/99"
    assert body["media"] == {"media_ids": ["m1"]} and body["text"].endswith(it.url)
    assert tw.calls[0].request.headers["authorization"] == "Bearer x-user-token"
    assert b'name="media_category"' in up.calls[0].request.content


@respx.mock
def test_x_oauth1_user_context_and_errors(live):
    live.x_oauth2_user_token = ""
    live.x_api_key, live.x_api_secret, live.x_access_token, live.x_access_token_secret = "k", "s", "t", "ts"
    route = respx.post(f"{X}/2/tweets").mock(return_value=httpx.Response(429, json={"title": "Too Many Requests"},
                                                                          headers={"x-rate-limit-reset": "1700"}))
    p = XPublisher(live, httpx.Client())
    from app.publishing.base import PublishError
    with pytest.raises(PublishError) as e:
        p.send(item(), p.prepare(item()))
    assert e.value.retryable and e.value.detail["rate_limit_reset"] == "1700"
    assert route.calls[0].request.headers["authorization"].startswith('OAuth oauth_consumer_key="k"')
    route.mock(return_value=httpx.Response(403, json={"detail": "not permitted"}))
    with pytest.raises(PublishError, match="write permission"):
        p.send(item(), p.prepare(item()))


def test_x_not_configured_lists_what_is_missing(settings):
    m = XPublisher(settings).missing_config()
    assert "X_ENABLED=true" in m and any("X_OAUTH2_USER_TOKEN" in x for x in m)


# --- Facebook ------------------------------------------------------------------------------------

@respx.mock
def test_facebook_feed_post_with_link_and_appsecret_proof(live):
    live.facebook_app_secret = "app-secret"
    route = respx.post(f"{FB}/123/feed").mock(return_value=httpx.Response(200, json={"id": "123_456"}))
    p = FacebookPublisher(live, httpx.Client())
    res = p.send(item(), p.prepare(item()))
    form = dict(x.split("=", 1) for x in route.calls[0].request.content.decode().split("&"))
    assert res.status == "published" and res.external_id == "123_456"
    assert form["link"].startswith("https%3A%2F%2Fagency.test") and form["access_token"] == "page-token"
    assert form["appsecret_proof"] == appsecret_proof("page-token", "app-secret")


@respx.mock
def test_facebook_photo_post(live):
    route = respx.post(f"{FB}/123/photos").mock(return_value=httpx.Response(200, json={"id": "p1", "post_id": "123_9"}))
    p = FacebookPublisher(live, httpx.Client())
    it = item(url=None, media_urls=["https://cdn.test/a.png"])
    res = p.send(it, p.prepare(it))
    assert route.called and res.external_id == "123_9"


@respx.mock
@pytest.mark.parametrize("code,match,retry", [(190, "token invalid or expired", False),
                                              (200, "missing permission", False),
                                              (32, "rate limited", True), (368, "policy", False)])
def test_facebook_error_codes(live, code, match, retry):
    from app.publishing.base import PublishError
    respx.post(f"{FB}/123/feed").mock(return_value=httpx.Response(400, json={"error": {"code": code, "message": "m"}}))
    p = FacebookPublisher(live, httpx.Client())
    with pytest.raises(PublishError, match=match) as e:
        p.send(item(), p.prepare(item()))
    assert e.value.retryable is retry


@respx.mock
def test_facebook_token_helpers(live):
    live.facebook_app_id, live.facebook_app_secret = "app", "sec"
    respx.get(f"{FB}/debug_token").mock(return_value=httpx.Response(200, json={"data": {
        "is_valid": True, "type": "PAGE", "expires_at": 0, "scopes": ["pages_read_engagement"]}}))
    respx.get(f"{FB}/oauth/access_token").mock(return_value=httpx.Response(200, json={"access_token": "long"}))
    respx.get(f"{FB}/me/accounts").mock(return_value=httpx.Response(200, json={"data": [
        {"id": "123", "name": "Agency", "access_token": "pt", "tasks": ["CREATE_CONTENT"]}]}))
    p = FacebookPublisher(live, httpx.Client())
    assert p.debug_token()["missing_scopes"] == ["pages_manage_posts"]
    assert p.exchange_long_lived_user_token("short")["access_token"] == "long"
    assert p.page_tokens("long")[0]["access_token"] == "pt"


# --- Google ----------------------------------------------------------------------------------------

JOB_PAGE = """<html><script type="application/ld+json">{"@context":"https://schema.org",
  "@type":"JobPosting","title":"Contract Python developer"}</script></html>"""
LIVE_PAGE = """<script type="application/ld+json">{"@type":"VideoObject","name":"Demo day",
  "publication":{"@type":"BroadcastEvent","isLiveBroadcast":true}}</script>"""
BLOG_PAGE = """<script type="application/ld+json">{"@type":"BlogPosting","headline":"AI dashboards"}</script>"""


def test_structured_data_detection():
    assert "JobPosting" in structured_data_types(JOB_PAGE)
    assert "BroadcastEvent" in structured_data_types(LIVE_PAGE)  # nested in VideoObject
    assert structured_data_types(BLOG_PAGE) == {"BlogPosting"}


@respx.mock
def test_google_indexing_api_only_for_verified_jobposting_pages(live):
    url = "https://agency.test/jobs/1"
    respx.get(url).mock(return_value=httpx.Response(200, text=JOB_PAGE))
    idx = respx.post(INDEXING_URL).mock(return_value=httpx.Response(200, json={"urlNotificationMetadata": {"url": url}}))
    p = google(live)
    it = item(url=url, schema_type="JobPosting")
    res = p.send(it, p.prepare(it))
    assert res.status == "submitted" and json.loads(idx.calls[0].request.content) == {"url": url, "type": "URL_UPDATED"}
    assert idx.calls[0].request.headers["authorization"] == "Bearer g-token"


@respx.mock
def test_google_blog_post_never_uses_indexing_api(live):
    idx = respx.post(INDEXING_URL).mock(return_value=httpx.Response(200, json={}))
    sm = respx.put(url__startswith="https://www.googleapis.com/webmasters/v3/sites/sc-domain%3Aagency.test/sitemaps/")\
        .mock(return_value=httpx.Response(204))
    respx.post(INSPECT_URL).mock(return_value=httpx.Response(200, json={"inspectionResult": {"indexStatusResult": {
        "verdict": "NEUTRAL", "coverageState": "URL is unknown to Google"}}}))
    p = google(live)
    it = item(schema_type="BlogPosting")
    res = p.send(it, p.prepare(it))
    assert not idx.called and sm.called
    assert res.status == "manual_required" and res.detail["sitemap_submitted"] == live.google_sitemap_url
    assert res.detail["inspection"]["coverageState"] == "URL is unknown to Google"
    assert any("Request indexing" in s for s in res.detail["manual_steps"])


@respx.mock
def test_google_declared_jobposting_without_markup_is_not_sent(live):
    url = "https://agency.test/jobs/2"
    respx.get(url).mock(return_value=httpx.Response(200, text=BLOG_PAGE))
    idx = respx.post(INDEXING_URL).mock(return_value=httpx.Response(200, json={}))
    respx.put(url__startswith="https://www.googleapis.com/webmasters").mock(return_value=httpx.Response(204))
    respx.post(INSPECT_URL).mock(return_value=httpx.Response(200, json={}))
    p = google(live)
    it = item(url=url, schema_type="JobPosting")
    prepared = p.prepare(it)
    assert prepared["route"] == "search_console" and "no JobPosting" in prepared["why"]
    p.send(it, prepared)
    assert not idx.called


@respx.mock
def test_google_quota_error_is_retryable(live):
    from app.publishing.base import PublishError
    url = "https://agency.test/jobs/1"
    respx.get(url).mock(return_value=httpx.Response(200, text=JOB_PAGE))
    respx.post(INDEXING_URL).mock(return_value=httpx.Response(429, json={"error": {"message": "Quota exceeded"}}))
    p = google(live)
    it = item(url=url, schema_type="JobPosting")
    with pytest.raises(PublishError) as e:
        p.send(it, p.prepare(it))
    assert e.value.retryable


# --- freelance + distribution service ----------------------------------------------------------------

def _content(db, **kw):
    doc = {"title": "Python automation for small businesses", "body": "We automate invoicing and reports. "
           "Contact me at sales@agency.test or https://agency.test", "url": "https://agency.test/automation",
           "media_urls": [], "schema_type": "BlogPosting", "variants": {}}
    doc.update(kw)
    return db.content.insert_one(doc).inserted_id


def test_freelance_copy_strips_contact_details_and_limits_length():
    v = enforce_limits("fiverr", {"title": "I will " + "x" * 200, "text": "Email me a@b.test or visit https://x.test " * 100,
                                  "tags": list("abcdefg")}, None)
    assert len(v["title"]) == 80 and len(v["text"]) <= 1200 and "@" not in v["text"] and "https" not in v["text"]
    assert len(v["tags"]) == 5


@respx.mock
def test_dry_run_sends_nothing_and_manual_tasks_are_created(db, live):
    live.publish_dry_run = True
    cid = _content(db)
    res = distribute(db, live, cid, ["x", "facebook", "upwork", "fiverr", "freelancer", "linkedin"])
    status = {r["platform"]: r["status"] for r in res}
    assert status == {"x": "dry_run", "facebook": "dry_run", "upwork": "manual_required",
                      "fiverr": "manual_required", "freelancer": "manual_required", "linkedin": "skipped"}
    assert len(respx.calls) == 0  # nothing left the machine
    x_payload = next(r for r in res if r["platform"] == "x")["payload"]
    assert x_payload["weighted_length"] <= 280
    task = next(r for r in res if r["platform"] == "upwork")["detail"]["task"]
    assert "sales@agency.test" not in task["copy"]["text"] and task["steps"]


@respx.mock
def test_platforms_fail_independently_and_publishing_is_idempotent(db, live):
    respx.post(f"{X}/2/tweets").mock(return_value=httpx.Response(500, json={"title": "down"}))
    respx.post(f"{FB}/123/feed").mock(return_value=httpx.Response(200, json={"id": "123_1"}))
    cid = _content(db)
    pubs = build_publishers(live, httpx.Client())
    first = {r["platform"]: r for r in distribute(db, live, cid, ["x", "facebook"], publishers=pubs)}
    assert first["x"]["status"] == "failed" and first["x"]["retryable"] is True
    assert first["facebook"]["status"] == "published"
    assert "page-token" not in json.dumps(first["facebook"]["payload"], default=str)  # secrets redacted
    again = {r["platform"]: r for r in distribute(db, live, cid, ["facebook"], publishers=pubs)}
    assert again["facebook"]["status"] == "skipped" and "already published" in again["facebook"]["error"]


def test_disabled_platform_is_skipped_with_reason(db, settings):
    cid = _content(db)
    (res,) = distribute(db, settings, cid, ["facebook"])
    assert res["status"] == "skipped" and "FACEBOOK_PAGE_ID" in res["error"]


def test_manual_task_completion(db, live):
    cid = _content(db)
    (res,) = distribute(db, live, cid, ["fiverr"])
    assert complete_manual(db, res["_id"], "https://www.fiverr.com/agency/python-automation")
    assert db.publications.find_one({"_id": res["_id"]})["status"] == "published"
    assert not complete_manual(db, res["_id"], "again")  # only pending manual tasks


# --- content generation (Groq) ---------------------------------------------------------------------------

@respx.mock
def test_content_generation_enforces_platform_rules(settings):
    settings.groq_api_key, settings.groq_content_model = "gsk_test", "llama-content"
    route = respx.post(GROQ_URL).mock(return_value=groq_reply({
        "x": {"text": "We build Power BI dashboards that your team will actually use. " * 8},
        "fiverr": {"title": "I will build your Power BI dashboard", "text": "DM me on telegram at @me", "tags": ["bi"]},
    }))
    gen = ContentGenerator(settings, GroqLLM(settings, http_client=httpx.Client()))
    out = gen.generate("Dashboards", "We build dashboards", ["x", "fiverr", "bogus"], url="https://agency.test/bi")
    assert set(out) == {"x", "fiverr"}
    assert x_weighted_length(out["x"]["text"]) <= 280 and out["x"]["text"].endswith("https://agency.test/bi")
    assert "telegram" not in out["fiverr"]["text"].lower()
    assert json.loads(route.calls[0].request.content)["model"] == "llama-content"


def test_content_api_end_to_end(db, settings):
    from app.config import get_settings
    from app.db import get_db
    from app.main import app
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as c:
            plats = {p["platform"]: p for p in c.get("/api/publishing/platforms").json()["platforms"]}
            assert set(plats) == {"x", "facebook", "google", "upwork", "fiverr", "freelancer"}
            assert plats["upwork"]["automated"] is False and plats["x"]["enabled"] is False
            cid = c.post("/api/content", json={"title": "Data cleaning service", "body": "We clean data."}).json()["id"]
            assert c.post(f"/api/content/{cid}/generate", json={"platforms": ["x"]}).status_code == 502  # no key
            res = c.post(f"/api/content/{cid}/publish", json={"platforms": ["fiverr", "x"]}).json()["results"]
            assert [r["status"] for r in res] == ["manual_required", "skipped"]
            pid = res[0]["id"]
            assert c.post(f"/api/publications/{pid}/complete", json={"external_url": "https://fiverr.com/x"}).json()["ok"]
            assert c.get(f"/api/content/{cid}").json()["publications"][0]["status"] in ("published", "skipped")
    finally:
        app.dependency_overrides.clear()
