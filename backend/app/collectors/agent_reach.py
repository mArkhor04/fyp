"""Adapter for Agent-Reach (https://github.com/Panniantong/Agent-Reach).

Agent-Reach is a CLI that gives AI agents one JSON interface to many
platforms:  `agent-reach <channel> <action> [args]`  ->
    {schema_version, ok, channel, action, backend, items[], meta, error}
where each item is {title, url, author, published_at, text, raw}.

Our project uses the real Agent-Reach tool (installed from GitHub, called as
a subprocess) - we do not re-implement it. It is used in three places:
  1. Lead *collection* (this module): `agent-reach web search` finds hiring
     posts on Reddit hiring boards, freelance/RFP pages and companies asking
     for a development partner.
  2. *Full-text reading*: `agent-reach web read` fetches the complete post when
     a search result only has a snippet or no date.
  3. The *enrichment agent* (app.enrichment.agent) reads a qualified lead's
     own website with `web read` to find its published contact email.

Sources with no Agent-Reach equivalent stay native: Hacker News (Agent-Reach
has no HN channel) and GitHub *issues* (Agent-Reach `github search` only
searches repositories).

SOURCE POLICY
-------------
X search can use either the public index or an account the user connects in
Agent-Reach's browser. LinkedIn discovery uses the web search index because
its dedicated channel is for job listings.

  * ALLOWED_CHANNELS  - may be enabled in sources.yaml
  * BLOCKED_CHANNELS  - refused in code, cannot be enabled from config
Any other channel is refused until it is reviewed and added here.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import unquote, urlsplit

from ..models import RawItem
from ..pipeline.recency import parse_publication_date
from .base import Collector, CollectorError

# channel -> actions we allow, with the reason recorded for the compliance doc
# Verified against Agent-Reach v1.6.1 (`agent-reach channels`, agent_reach/channels/*.py).
# channel -> allowed actions, the ONLY backend that may serve them (None = the
# channel's own default backend), and why it is acceptable.
ALLOWED_CHANNELS: dict[str, dict[str, Any]] = {
    "web": {"actions": {"search", "read"}, "backend": None,
            "why": "Exa hosted search (no key) + Jina Reader for public pages; no login, no browser"},
    "github": {"actions": {"search", "read"}, "backend": None,
               "why": "GitHub REST API (gh CLI or public API); documented"},
    "v2ex": {"actions": {"node", "read", "hot"}, "backend": None,
             "why": "V2EX's public JSON API (/api/topics/show.json); no login"},
    # Platform searches only through `--backend public-web`: Agent-Reach then runs an
    # Exa search scoped with site: filters and never falls back to the browser. The
    # platform itself is not contacted; its default `opencli` backend (a logged-in
    # browser session) stays blocked.
    "reddit": {"actions": {"search"}, "backend": "public-web",
               "why": "search-index results for reddit.com/r/ only; the opencli browser backend is blocked"},
    "twitter": {"actions": {"search"}, "backend": "public-web",
                "alternate_backends": {"opencli"},
                "why": "public index search or live search in the user-connected Agent-Reach browser"},
    "facebook": {"actions": {"search"}, "backend": "public-web",
                 "why": "search-index results for facebook.com only; the opencli browser backend is blocked"},
}

BLOCKED_CHANNELS: dict[str, str] = {
    "linkedin": "The dedicated channel searches job listings. Public posts use Agent-Reach web search.",
    "instagram": "Browser-session automation (opencli); its search finds users, not posts",
    "xiaohongshu": "Browser-session automation (opencli); not a target market",
    "boss": "Browser-session automation; a job-seeker recruiting platform, not a client market",
}


class PolicyViolation(CollectorError):
    pass


def check_policy(channel: str, action: str, backend: Optional[str] = None) -> None:
    if channel in BLOCKED_CHANNELS:
        raise PolicyViolation(f"Agent-Reach channel '{channel}' is blocked: {BLOCKED_CHANNELS[channel]}")
    rule = ALLOWED_CHANNELS.get(channel)
    if rule is None:
        raise PolicyViolation(f"Agent-Reach channel '{channel}' has not been reviewed for compliance")
    if action not in rule["actions"]:
        raise PolicyViolation(f"Agent-Reach action '{channel} {action}' is not allowed")
    if rule["backend"] is not None and backend not in {rule["backend"], *rule.get("alternate_backends", ())}:
        raise PolicyViolation(f"Agent-Reach '{channel} {action}' is only allowed with --backend "
                              f"set explicitly ({rule['why']})")
    if rule["backend"] is None and backend not in (None,):
        raise PolicyViolation(f"Agent-Reach '{channel}': backend override '{backend}' is not allowed")


def resolve_binary(binary: str) -> Optional[str]:
    """Find the agent-reach executable: PATH first, then next to this Python
    (e.g. backend/.venv/Scripts/agent-reach.exe when installed into the venv)."""
    found = shutil.which(binary)
    if found:
        return found
    scripts = Path(sys.executable).parent
    for name in (binary, f"{binary}.exe", "agent-reach", "agent-reach.exe"):
        cand = scripts / name
        if cand.is_file():
            return str(cand)
    return None


INSTALL_HINT = ("agent-reach is not installed in this environment. With the venv active run: "
                "pip install -r requirements.txt   (installs Agent-Reach v1.6.1 from GitHub)")


class AgentReachClient:
    """Thin, policy-checked wrapper around the real `agent-reach` CLI."""

    def __init__(self, binary: str = "agent-reach", timeout: float = 90.0, runner=None):
        self.binary = binary
        self.timeout = timeout
        self._runner = runner or subprocess.run

    def path(self) -> Optional[str]:
        return resolve_binary(self.binary)

    def available(self) -> bool:
        return self.path() is not None

    def call(self, channel: str, action: str, *args: str, limit: Optional[int] = None,
             backend: Optional[str] = None) -> list[dict]:
        return self.call_envelope(channel, action, *args, limit=limit, backend=backend)["items"]

    def call_envelope(self, channel: str, action: str, *args: str, limit: Optional[int] = None,
                      backend: Optional[str] = None) -> dict:
        """Run one policy-checked command; return the full JSON envelope (ok=True only).

        The envelope's `backend` says which backend really answered (e.g. `jina` or
        its `exa` fallback for `web read`), which decides whether a date is trusted."""
        check_policy(channel, action, backend)
        return self._run([channel, action, *args], limit=limit, backend=backend, what=f"{channel} {action}")

    def meta(self, *argv: str) -> dict:
        """Unpoliced read-only metadata commands: `channels`, `doctor`."""
        if argv[0] not in ("channels", "doctor"):
            raise PolicyViolation(f"agent-reach {argv[0]} is not a metadata command")
        return self._run(list(argv), what=argv[0], timeout_flag=False)

    def open_x_login(self) -> None:
        """Open X's own sign-in page in the dedicated Agent-Reach browser."""
        self._run(["login", "twitter"], what="X sign-in", timeout_flag=False)

    def _run(self, args: list[str], limit: Optional[int] = None, backend: Optional[str] = None,
             what: str = "", timeout_flag: bool = True) -> dict:
        exe = self.path() if self._runner is subprocess.run else self.binary
        if exe is None:
            raise CollectorError(INSTALL_HINT)
        argv = [exe, *args]
        if limit is not None:
            argv += ["--limit", str(limit)]
        if backend:
            argv += ["--backend", backend]
        if timeout_flag:
            argv += ["--timeout", str(int(self.timeout))]
        # Force UTF-8 both ways: on Windows the console code page would otherwise
        # garble non-English titles in Agent-Reach's JSON output.
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        try:
            proc = self._runner(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=self.timeout + 15, env=env)
        except FileNotFoundError as exc:
            raise CollectorError(INSTALL_HINT) from exc
        except subprocess.TimeoutExpired as exc:
            raise CollectorError(f"agent-reach {what} timed out") from exc
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            detail = (proc.stdout or proc.stderr or "")[:300]
            raise CollectorError(f"agent-reach returned non-JSON output: {detail!r}") from exc
        if not envelope.get("ok"):
            err = envelope.get("error") or {}
            attempts = (envelope.get("meta") or {}).get("attempts") or []
            paused = next((a for a in attempts if a.get("skipped") and a.get("retry_after_seconds")), None)
            msg = f"agent-reach {what}: {err.get('code')}: {err.get('message')}"
            if paused:
                msg += f" (Agent-Reach paused this backend for {paused['retry_after_seconds']}s after a failure)"
            raise CollectorError(msg)
        envelope.setdefault("items", [])
        return envelope


# Exclude marketplaces and job boards from general web discovery. The
# dedicated LinkedIn post source only accepts dated activity URLs.
DEFAULT_EXCLUDE_HOSTS = {
    "upwork.com", "fiverr.com", "freelancer.com", "toptal.com", "guru.com", "peopleperhour.com",
    "linkedin.com", "indeed.com", "glassdoor.com", "clutch.co", "goodfirms.co", "designrush.com",
    "contra.com", "arc.dev", "turing.com", "gun.io", "codementor.io", "truelancer.com",
    "workana.com", "99designs.com", "dribbble.com", "behance.net", "medium.com", "quora.com",
    "youtube.com", "wikipedia.org",
}


def _excluded(url: str, extra: set[str], *, linkedin_posts: bool = False) -> bool:
    host = _host(url)
    defaults = DEFAULT_EXCLUDE_HOSTS - {"linkedin.com"} if linkedin_posts else DEFAULT_EXCLUDE_HOSTS
    return any(host == h or host.endswith("." + h) for h in defaults | extra)


# Agent-Reach can return a site's block / login wall as a successful read
# (e.g. reddit: "You've been blocked by network security"). Never store those.
BLOCK_PAGE_RE = re.compile(
    r"blocked by network security|you've been blocked|log in to your \w+ account|"
    r"verify you are (a )?human|access denied|enable javascript and cookies|captcha|"
    r"checking your browser|unusual traffic", re.I)


def is_block_page(text: str) -> bool:
    return bool(text) and len(text) < 3000 and bool(BLOCK_PAGE_RE.search(text))


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.").removeprefix("old.")


# X/Twitter post ids are "snowflakes": the top bits are milliseconds since the
# Twitter epoch, so a status URL carries its own exact creation time.
_TWITTER_STATUS_RE = re.compile(
    r"/(?:[^/]+|i/web)/status(?:es)?/(\d{15,20})(?:/|$)"
)
_TWITTER_EPOCH_MS = 1288834974657
_LINKEDIN_ACTIVITY_RE = re.compile(
    r"(?:/posts/[^/]+-activity-(\d{19})(?:-[^/]+)?|/feed/update/urn:li:activity:(\d{19}))/?"
)


def twitter_snowflake_time(url: str) -> Optional[datetime]:
    parts = urlsplit(url or "")
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or host.removeprefix("www.").removeprefix("mobile.") not in {
        "x.com", "twitter.com",
    }:
        return None
    match = _TWITTER_STATUS_RE.match(parts.path)
    return _snowflake_time(match.group(1), _TWITTER_EPOCH_MS) if match else None


def linkedin_activity_time(url: str) -> Optional[datetime]:
    parts = urlsplit(url or "")
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not (host == "linkedin.com" or host.endswith(".linkedin.com")):
        return None
    match = _LINKEDIN_ACTIVITY_RE.fullmatch(unquote(parts.path))
    return _snowflake_time(match.group(1) or match.group(2)) if match else None


def _snowflake_time(post_id: str, epoch_ms: int = 0) -> Optional[datetime]:
    ms = (int(post_id) >> 22) + epoch_ms
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


class AgentReachCollector(Collector):
    """Lead collection through Agent-Reach (the primary discovery engine).

    sources.yaml options
    --------------------
    channel / action     web search (default) | reddit/twitter/facebook search | v2ex node
    backend              public-web for reddit/facebook, public-web or opencli for twitter
    linkedin_posts       restrict web search to public LinkedIn posts with an activity ID
    queries              built-in search queries (search actions); replaced by the run's
                         keywords when the user chose some (see collectors.keywords)
    nodes                V2EX node names (v2ex node), e.g. ["outsourcing"]
    limit                results per query / node (default 10)
    exclude_hosts        extra domains to drop in addition to job boards and marketplaces
    url_contains         keep only results whose URL contains one of these strings
    title_include        regex; keep only results whose title matches (e.g. "\\[hiring\\]")
    title_exclude        regex; drop results whose title matches (e.g. "\\[for hire\\]")
    read_full            web channel only: `agent-reach web read` each kept result for the full
                         text and the page's own publication date (Jina Reader). REQUIRED for
                         general web results to become leads: search-index dates are never accepted.
    max_reads            cap on web-read calls per run (default 30)
    add_current_month    append the current month and year to every query

    Publication dates by route
    --------------------------
    v2ex node            API `created` (creation time)               -> platform_created
    twitter search       decoded from the status id (snowflake)      -> platform_id
    linkedin_posts       decoded from the activity id                -> platform_id
    web read (Jina)      the page's own "Published Time" metadata    -> page_published
    any search result    the search index's date (Exa)               -> NOT accepted
    web read via Exa     (fallback when Jina fails) index date       -> NOT accepted
    """

    kind = "agent_reach"

    def _client(self) -> "AgentReachClient":
        return AgentReachClient(self.settings.agent_reach_bin, self.settings.agent_reach_timeout)

    def collect(self) -> Iterable[RawItem]:
        o = self.options
        channel = o.get("channel", "web")
        action = o.get("action", "search")
        backend = o.get("backend")
        check_policy(channel, action, backend)  # fail fast, before any network call
        client = self._client()
        if not client.available():
            raise CollectorError(INSTALL_HINT)
        if channel == "v2ex" and action == "node":
            yield from self._v2ex(client, o)
        else:
            yield from self._search(client, o, channel, action, backend)

    # -- V2EX -------------------------------------------------------------------
    def _v2ex(self, client: "AgentReachClient", o: dict) -> Iterable[RawItem]:
        limit = int(o.get("limit", 20))
        errors, got = [], 0
        for node in o.get("nodes", ["outsourcing"]):
            try:
                items = client.call("v2ex", "node", node, limit=limit)
            except PolicyViolation:
                raise
            except CollectorError as e:
                errors.append(str(e))
                continue
            for it in items:
                url = it.get("url")
                if not url:
                    continue
                got += 1
                # V2EX has no search: with keywords, keep only board posts that contain one
                hits = self.keyword_filter(f"{it.get('title') or ''}\n{it.get('text') or ''}")
                if hits == []:
                    continue
                yield RawItem(
                    source=self.name, source_id=url, url=url, title=(it.get("title") or "").strip() or url,
                    text=(it.get("text") or "")[:20000], author=it.get("author"),
                    posted_at=parse_publication_date(it.get("published_at")),
                    date_source="platform_created" if it.get("published_at") else None,
                    extra={"agent_reach_channel": "v2ex", "collected_via": "agent-reach v2ex node",
                           "node": node, "site": "v2ex.com", **({"keywords_matched": hits} if hits else {})},
                )
        if errors and not got:
            raise CollectorError("; ".join(dict.fromkeys(errors))[:500])

    # -- search (web / platform public-web) ----------------------------------------
    def _search(self, client: "AgentReachClient", o: dict, channel: str, action: str,
                backend: Optional[str]) -> Iterable[RawItem]:
        limit = int(o.get("limit", 10))
        url_contains = [u.lower() for u in o.get("url_contains", [])]
        exclude_hosts = {h.lower().removeprefix("www.") for h in o.get("exclude_hosts", [])}
        inc = re.compile(o["title_include"], re.I) if o.get("title_include") else None
        exc = re.compile(o["title_exclude"], re.I) if o.get("title_exclude") else None
        linkedin_posts = channel == "web" and action == "search" and o.get("linkedin_posts")
        read_full = bool(o.get("read_full", False)) and channel == "web" and not linkedin_posts
        reads_left = int(o.get("max_reads", 30))
        seen: set[str] = set()
        errors: list[str] = []
        now = datetime.now(timezone.utc)
        cutoff = self.earliest()
        suffix = now.strftime(" %B %Y") if o.get("add_current_month") else ""

        for kw, query in self.search_queries():
            q = f"{query}{suffix}"
            if linkedin_posts:
                q = f"site:linkedin.com/posts/ {q} in published posts since {cutoff.date()}"
            elif channel == "twitter" and backend == "opencli":
                q = f"{q} since:{cutoff.date()}"
                if self.window and self.window.end:
                    q += f" until:{self.window.end.date() + timedelta(days=1)}"
            try:
                results = client.call(channel, action, q, limit=limit, backend=backend)
            except PolicyViolation:
                raise
            except CollectorError as e:  # one failing query must not stop the others
                errors.append(str(e))
                if "paused this backend" in str(e):
                    break  # Agent-Reach itself paused the provider; further queries would be skipped
                continue
            fetched_at = datetime.now(timezone.utc)
            for it in results:
                url = it.get("url")
                if not url or url in seen:
                    continue
                if linkedin_posts:
                    published = linkedin_activity_time(url)
                elif channel == "twitter":
                    published = twitter_snowflake_time(url)
                else:
                    published = None
                if (linkedin_posts or channel == "twitter") and published is None:
                    continue
                if _excluded(url, exclude_hosts, linkedin_posts=bool(linkedin_posts)):
                    continue
                if url_contains and not any(u in url.lower() for u in url_contains):
                    continue
                title = (it.get("title") or "").strip()
                if inc and not inc.search(title):
                    continue
                if exc and exc.search(title):
                    continue
                seen.add(url)
                text = it.get("text") or ""
                via = f"agent-reach {channel} {action}" + (f" --backend {backend}" if backend else "")
                # The search result's date comes from the search engine's index (Exa). It
                # may be an index/crawl date, so it is NEVER used as the publication date;
                # it only lets us skip page reads for results the index already calls old.
                index_date = parse_publication_date(it.get("published_at"), fetched_at)
                date_source = "platform_id" if published else None
                too_old = index_date is not None and index_date < cutoff
                if read_full and reads_left > 0 and not too_old and date_source is None:
                    reads_left -= 1
                    try:
                        env = client.call_envelope("web", "read", url)
                        page = env["items"]
                        page_text = (page[0].get("text") or "") if page else ""
                        if is_block_page(page_text):
                            errors.append(f"{_host(url)} blocked the page reader")
                        elif page_text:
                            if len(page_text) > len(text):
                                text = page_text
                            page_date = parse_publication_date(page[0].get("published_at"), datetime.now(timezone.utc))
                            # only Jina reads the page's own metadata; the Exa fallback is index data
                            if page_date is not None and env.get("backend") == "jina":
                                published, date_source = page_date, "page_published"
                            via += f" + web read ({env.get('backend')})"
                    except CollectorError as e:
                        errors.append(str(e))
                if is_block_page(text):
                    continue
                yield RawItem(
                    source=self.name,
                    source_id=url,
                    url=url,
                    title=title or url,
                    text=text[:20000],
                    author=it.get("author"),
                    posted_at=published,
                    date_source=date_source,
                    extra={"agent_reach_channel": channel, "collected_via": via,
                           "query": q, "site": _host(url), **({"keyword": kw} if kw else {}),
                           "index_date": index_date.isoformat() if index_date else None},
                )
        if errors and not seen:
            raise CollectorError("; ".join(dict.fromkeys(errors))[:500])
