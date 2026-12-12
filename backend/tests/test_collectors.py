import json
import subprocess
import time

import httpx
import pytest
import respx

from app.collectors import build_collectors
from app.collectors.agent_reach import AgentReachClient, AgentReachCollector, PolicyViolation, check_policy
from app.collectors.base import CollectorError
from app.collectors.github_api import GitHubIssuesCollector
from app.collectors.hn_algolia import API as HN, HNAlgoliaCollector
from app.collectors.reddit_api import API as RD, TOKEN_URL, RedditAPICollector

T = int(time.time())


@respx.mock
def test_hn_collects_top_level_and_filters_freelancer_thread(settings):
    respx.get(f"{HN}/search_by_date", params={"tags": "story,author_whoishiring"}).mock(
        return_value=httpx.Response(200, json={"hits": [
            {"objectID": "100", "title": "Ask HN: Who is hiring? (November 2026)", "created_at_i": T},
            {"objectID": "200", "title": "Ask HN: Freelancer? Seeking freelancer? (November 2026)", "created_at_i": T},
            {"objectID": "300", "title": "Ask HN: Who wants to be hired? (November 2026)", "created_at_i": T},
        ]}))
    respx.get(f"{HN}/search_by_date", params={"tags": "comment,story_100"}).mock(
        return_value=httpx.Response(200, json={"nbPages": 1, "hits": [
            {"objectID": "101", "parent_id": 100, "author": "a", "created_at_i": T,
             "comment_text": "Acme | Flutter dev | REMOTE<p>Build our app. jobs@acme.test"},
            {"objectID": "102", "parent_id": 101, "author": "b", "created_at_i": T, "comment_text": "a reply"},
        ]}))
    respx.get(f"{HN}/search_by_date", params={"tags": "comment,story_200"}).mock(
        return_value=httpx.Response(200, json={"nbPages": 1, "hits": [
            {"objectID": "201", "parent_id": 200, "author": "c", "created_at_i": T,
             "comment_text": "SEEKING FREELANCER | Shop | Shopify rebuild"},
            {"objectID": "202", "parent_id": 200, "author": "d", "created_at_i": T,
             "comment_text": "SEEKING WORK | me | React dev"},
        ]}))
    items = list(HNAlgoliaCollector("hn", {}, settings).collect())
    assert [i.source_id for i in items] == ["101", "201"]
    assert all(i.date_source == "platform_created" and i.posted_at.tzinfo for i in items)
    assert items[0].title == "Acme | Flutter dev | REMOTE" and "Build our app" in items[0].text


@respx.mock
def test_reddit_uses_oauth_and_keeps_only_hiring(settings, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    tok = respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t"}))
    route = respx.get(f"{RD}/r/forhire/new").mock(return_value=httpx.Response(200, json={"data": {"children": [
        {"data": {"id": "a", "title": "[Hiring] Need app dev", "selftext": "x", "author": "u", "created_utc": T,
                  "permalink": "/r/forhire/a"}},
        {"data": {"id": "b", "title": "[For Hire] I build apps", "author": "v", "created_utc": T}},
        {"data": {"id": "c", "title": "[Hiring] removed", "author": "[deleted]", "created_utc": T}},
    ]}}))
    items = list(RedditAPICollector("reddit", {"subreddits": ["forhire"]}, settings).collect())
    assert tok.called and route.calls[0].request.headers["Authorization"] == "bearer t"
    assert [i.source_id for i in items] == ["a"]


def test_reddit_requires_credentials(settings):
    settings.reddit_client_id = ""
    with pytest.raises(CollectorError):
        list(RedditAPICollector("reddit", {}, settings).collect())


@respx.mock
def test_github_skips_pull_requests(settings):
    respx.get("https://api.github.com/search/issues").mock(return_value=httpx.Response(200, json={"items": [
        {"id": 1, "title": "Paid: need developer", "body": "b", "html_url": "https://github.com/o/r/issues/1",
         "user": {"login": "o"}, "created_at": "2026-11-01T00:00:00Z", "repository_url": "https://api.github.com/repos/o/r"},
        {"id": 2, "title": "PR", "pull_request": {}, "created_at": "2026-11-01T00:00:00Z"},
    ]}))
    items = list(GitHubIssuesCollector("gh", {"queries": ["q"]}, settings).collect())
    assert len(items) == 1 and items[0].extra["repo"] == "o/r"


# --- Agent-Reach ---------------------------------------------------------------------

@pytest.mark.parametrize("channel", ["linkedin", "reddit", "twitter", "facebook", "instagram"])
def test_policy_blocks_login_based_channels(channel):
    with pytest.raises(PolicyViolation):
        check_policy(channel, "search")


def test_policy_blocks_unreviewed_channel_and_action():
    with pytest.raises(PolicyViolation):
        check_policy("bilibili", "search")
    check_policy("web", "read")


def fake_runner(envelope):
    def run(argv, **kw):
        run.argv = argv
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envelope), stderr="")
    return run


def test_agent_reach_client_parses_envelope():
    r = fake_runner({"ok": True, "items": [{"title": "t", "url": "https://a.test", "text": "x"}]})
    items = AgentReachClient(runner=r).call("web", "search", "need developer", limit=3)
    assert items[0]["url"] == "https://a.test"
    assert r.argv[:4] == ["agent-reach", "web", "search", "need developer"] and "--limit" in r.argv


def test_agent_reach_client_raises_on_error_envelope():
    r = fake_runner({"ok": False, "error": {"code": "RATE_LIMITED", "message": "slow down"}})
    with pytest.raises(CollectorError, match="RATE_LIMITED"):
        AgentReachClient(runner=r).call("web", "search", "q")


def test_agent_reach_client_never_spawns_for_blocked_channel():
    def boom(*a, **k):
        raise AssertionError("must not run")
    with pytest.raises(PolicyViolation):
        AgentReachClient(runner=boom).call("linkedin", "jobs", "dev")


def test_agent_reach_collector_config_cannot_enable_linkedin(settings):
    c = AgentReachCollector("ar", {"channel": "linkedin", "action": "jobs", "queries": ["x"]}, settings)
    with pytest.raises(PolicyViolation):
        list(c.collect())


def test_registry_builds_enabled_sources(settings):
    names = [c.name for c in build_collectors(settings)]
    assert {"ar_web_dev_partner", "hn_whoishiring", "github_paid_issues"} <= set(names)
    assert "reddit_hiring" not in names     # official API: needs keys, off by default
    assert "ar_reddit_hiring" not in names  # search-index dates only -> disabled


def fake_cli(monkeypatch, responses):
    """Patch subprocess.run so AgentReachClient talks to a fake agent-reach CLI.
    `responses` maps (channel, action, first_arg) -> envelope dict."""
    import app.collectors.agent_reach as ar
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        assert kw["encoding"] == "utf-8" and kw["env"]["PYTHONIOENCODING"] == "utf-8"
        env = responses.get((argv[1], argv[2], argv[3]), {"ok": False, "error": {"code": "NOT_FOUND"}})
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(env), stderr="")

    monkeypatch.setattr(ar.subprocess, "run", run)
    monkeypatch.setattr(ar, "resolve_binary", lambda b: "C:/venv/Scripts/agent-reach.exe")
    return calls


def test_agent_reach_reddit_via_web_filters_and_reads_full_post(settings, monkeypatch):
    post = "https://www.reddit.com/r/forhire/comments/abc/hiring_react_dev/"
    calls = fake_cli(monkeypatch, {
        ("web", "search", "q1"): {"ok": True, "items": [
            {"title": "[Hiring] React dev for SaaS dashboard", "url": post, "text": "short", "published_at": None},
            {"title": "[For Hire] I build apps", "url": "https://www.reddit.com/r/forhire/comments/x/", "text": "x"},
            {"title": "Hiring trends 2026", "url": "https://blog.test/hiring", "text": "x"},
        ]},
        ("web", "search", "q2"): {"ok": False, "error": {"code": "RATE_LIMITED", "message": "slow"}},
        ("web", "read", post): {"ok": True, "backend": "jina", "items": [
            {"url": post, "text": "Full post: need React + FastAPI dev, remote, $40/hr", "published_at": "2026-11-05T10:00:00Z"}]},
    })
    c = AgentReachCollector("ar_reddit", {
        "channel": "web", "action": "search", "queries": ["q1", "q2"], "read_full": True,
        "url_contains": ["reddit.com/r/forhire"], "title_include": "hiring", "title_exclude": r"\[for hire\]"}, settings)
    items = list(c.collect())
    assert [i.url for i in items] == [post]                       # for-hire + off-site dropped
    assert items[0].text.startswith("Full post") and items[0].posted_at.day == 5
    assert items[0].date_source == "page_published"
    assert items[0].extra["collected_via"] == "agent-reach web search + web read (jina)"
    assert calls[0][0].endswith("agent-reach.exe") and ["web", "read", post] in [c[1:4] for c in calls]


def test_agent_reach_collector_reports_error_when_nothing_collected(settings, monkeypatch):
    fake_cli(monkeypatch, {("web", "search", "q"): {"ok": False, "error": {"code": "UPSTREAM_BROKEN", "message": "dns"}}})
    with pytest.raises(CollectorError, match="UPSTREAM_BROKEN"):
        list(AgentReachCollector("ar", {"queries": ["q"]}, settings).collect())


def test_agent_reach_not_installed_gives_install_hint(settings, monkeypatch):
    import app.collectors.agent_reach as ar
    monkeypatch.setattr(ar, "resolve_binary", lambda b: None)
    with pytest.raises(CollectorError, match="pip install -r requirements.txt"):
        list(AgentReachCollector("ar", {"queries": ["q"]}, settings).collect())


def test_resolve_binary_finds_exe_next_to_python(tmp_path, monkeypatch):
    import app.collectors.agent_reach as ar
    exe = tmp_path / "agent-reach.exe"
    exe.write_text("")
    monkeypatch.setattr(ar.shutil, "which", lambda b: None)
    monkeypatch.setattr(ar.sys, "executable", str(tmp_path / "python.exe"))
    assert ar.resolve_binary("agent-reach") == str(exe)


def test_agent_reach_drops_marketplace_pages(settings, monkeypatch):
    fake_cli(monkeypatch, {("web", "search", "need web developer"): {"ok": True, "items": [
        {"title": "Find Top Web Developers for Hire on Freelancer", "url": "https://www.freelancer.com/hire/web-development",
         "text": "x", "published_at": "2026-11-01"},
        {"title": "Hire the Best Web Developers", "url": "https://www.upwork.com/hire/web-developers/", "text": "x",
         "published_at": "2026-11-01"},
        {"title": "Greenroot RFP: member portal website", "url": "https://greenroot.test/rfp", "text": "x",
         "published_at": "2026-11-01"},
        {"title": "Some agency directory", "url": "https://directory.test/agencies", "text": "x",
         "published_at": "2026-11-01"},
    ]}})
    c = AgentReachCollector("ar", {"queries": ["need web developer"], "exclude_hosts": ["directory.test"]}, settings)
    assert [i.url for i in c.collect()] == ["https://greenroot.test/rfp"]


def test_agent_reach_skips_page_read_for_old_results_and_adds_month(settings, monkeypatch):
    from datetime import datetime, timezone
    month = datetime.now(timezone.utc).strftime(" %B %Y")
    calls = fake_cli(monkeypatch, {("web", "search", "q" + month): {"ok": True, "items": [
        {"title": "[Hiring] old", "url": "https://www.reddit.com/r/forhire/comments/old/", "text": "s",
         "published_at": "2024-01-01T00:00:00Z"}]}})
    c = AgentReachCollector("ar", {"queries": ["q"], "read_full": True, "add_current_month": True}, settings)
    items = list(c.collect())
    assert len(items) == 1 and not any(cl[2] == "read" for cl in calls)
    # the search index's date is never used as the publication date
    assert items[0].posted_at is None and items[0].date_source is None
    assert items[0].extra["index_date"].startswith("2024-01-01")


def test_agent_reach_block_page_never_replaces_or_becomes_a_lead(settings, monkeypatch):
    blocked = ("You've been blocked by network security. To continue, log in to your Reddit account "
               "or use your developer token")
    good = "https://co.test/rfp"
    fake_cli(monkeypatch, {
        ("web", "search", "q"): {"ok": True, "items": [
            {"title": "RFP website", "url": good, "text": "snippet about our RFP", "published_at": None},
            {"title": "wall", "url": "https://wall.test/x", "text": blocked, "published_at": "2026-11-01"}]},
        ("web", "read", good): {"ok": True, "items": [{"url": good, "text": blocked}]},
    })
    items = list(AgentReachCollector("ar", {"queries": ["q"], "read_full": True}, settings).collect())
    assert [i.url for i in items] == [good] and items[0].text == "snippet about our RFP"


def test_agent_reach_search_date_is_not_a_publication_date(settings, monkeypatch):
    """Recently indexed result whose page has no date -> undated (rejected later)."""
    url = "https://co.test/need-dev"
    fake_cli(monkeypatch, {
        ("web", "search", "q"): {"ok": True, "items": [
            {"title": "Need a developer", "url": url, "text": "short", "published_at": "2026-12-10T00:00:00Z"}]},
        ("web", "read", url): {"ok": True, "items": [{"url": url, "text": "We need a developer to build..."}]},
    })
    items = list(AgentReachCollector("ar", {"queries": ["q"], "read_full": True}, settings).collect())
    assert items[0].posted_at is None and items[0].date_source is None


def test_rss_uses_published_never_updated(settings):
    import app.collectors.rss_feed as rss
    feed = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>a</id><title>RFP: website</title><summary>Build a website</summary>
        <published>2026-12-08T10:00:00Z</published><updated>2026-12-10T10:00:00Z</updated></entry>
      <entry><id>b</id><title>RFP: app</title><summary>Build an app</summary>
        <updated>2026-12-10T10:00:00Z</updated></entry></feed>"""
    with respx.mock:
        respx.get("https://feed.test/rss").mock(return_value=httpx.Response(200, content=feed.encode()))
        items = list(rss.RSSCollector("rss", {"url": "https://feed.test/rss"}, settings).collect())
    a, b = items
    assert a.posted_at.day == 8 and a.date_source == "feed_published"
    assert b.posted_at is None and b.date_source is None
