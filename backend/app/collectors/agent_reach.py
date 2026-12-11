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

COMPLIANCE GATE
---------------
Several Agent-Reach channels work by driving a browser that re-uses the
user's logged-in session (OpenCLI / CloakBrowser). That is NOT a documented
API, and some of those platforms prohibit automated access in their terms.
The proposal (Section 4, Stage 1) limits collection to documented APIs or
explicitly permitted sources, and names LinkedIn as out of scope. So:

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
from urllib.parse import urlsplit

from ..models import RawItem
from ..pipeline.recency import cutoff_for, parse_publication_date
from .base import Collector, CollectorError

# channel -> actions we allow, with the reason recorded for the compliance doc
ALLOWED_CHANNELS: dict[str, dict[str, Any]] = {
    "github": {"actions": {"search", "read"},
               "why": "GitHub REST API (documented); gh CLI or public API backend"},
    "web": {"actions": {"search", "read"},
            "why": "Exa search index + Jina Reader for public pages; we only read pages "
                   "that publish contact channels, respecting robots.txt (see enrichment)"},
}

BLOCKED_CHANNELS: dict[str, str] = {
    "linkedin": "Out of scope in proposal; User Agreement prohibits scraping/automation",
    "twitter": "Browser-session automation, not the documented X API",
    "facebook": "Browser-session automation; Meta terms prohibit automated collection",
    "instagram": "Browser-session automation; Meta terms prohibit automated collection",
    "reddit": "Agent-Reach's reddit channel drives a logged-in browser. Public reddit posts are "
              "reached through the `web` channel instead (Exa index + Jina Reader, no login)",
    "xiaohongshu": "Browser-session automation; not a target market",
    "boss": "Browser-session automation; job-seeker platform, not a target market",
}


class PolicyViolation(CollectorError):
    pass


def check_policy(channel: str, action: str) -> None:
    if channel in BLOCKED_CHANNELS:
        raise PolicyViolation(f"Agent-Reach channel '{channel}' is blocked: {BLOCKED_CHANNELS[channel]}")
    rule = ALLOWED_CHANNELS.get(channel)
    if rule is None:
        raise PolicyViolation(f"Agent-Reach channel '{channel}' has not been reviewed for compliance")
    if action not in rule["actions"]:
        raise PolicyViolation(f"Agent-Reach action '{channel} {action}' is not allowed")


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

    def call(self, channel: str, action: str, *args: str, limit: Optional[int] = None) -> list[dict]:
        check_policy(channel, action)
        exe = self.path() if self._runner is subprocess.run else self.binary
        if exe is None:
            raise CollectorError(INSTALL_HINT)
        argv = [exe, channel, action, *args]
        if limit is not None:
            argv += ["--limit", str(limit)]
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
            raise CollectorError(f"agent-reach {channel} {action} timed out") from exc
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            detail = (proc.stdout or proc.stderr or "")[:300]
            raise CollectorError(f"agent-reach returned non-JSON output: {detail!r}") from exc
        if not envelope.get("ok"):
            err = envelope.get("error") or {}
            raise CollectorError(f"agent-reach {channel} {action}: {err.get('code')}: {err.get('message')}")
        return envelope.get("items", [])


# Marketplaces / job boards / talent agencies: their pages advertise *developers
# for hire*, they are not client leads, and several are out of scope in the
# proposal (Upwork, Fiverr, LinkedIn). Always dropped; extend per source with
# the `exclude_hosts` option.
DEFAULT_EXCLUDE_HOSTS = {
    "upwork.com", "fiverr.com", "freelancer.com", "toptal.com", "guru.com", "peopleperhour.com",
    "linkedin.com", "indeed.com", "glassdoor.com", "clutch.co", "goodfirms.co", "designrush.com",
    "contra.com", "arc.dev", "turing.com", "gun.io", "codementor.io", "truelancer.com",
    "workana.com", "99designs.com", "dribbble.com", "behance.net", "medium.com", "quora.com",
    "youtube.com", "wikipedia.org",
}


def _excluded(url: str, extra: set[str]) -> bool:
    host = _host(url)
    return any(host == h or host.endswith("." + h) for h in DEFAULT_EXCLUDE_HOSTS | extra)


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


class AgentReachCollector(Collector):
    """Lead collection through Agent-Reach.

    sources.yaml options
    --------------------
    channel / action     web search (default) or github search
    queries              list of search queries (Exa semantic search)
    limit                results per query (default 10)
    exclude_hosts        extra domains to drop (marketplaces like upwork.com, fiverr.com,
                         freelancer.com, linkedin.com are always dropped)
    url_contains         keep only results whose URL contains one of these strings
                         (e.g. ["reddit.com/r/forhire", "reddit.com/r/hiring"])
    title_include        regex; keep only results whose title matches (e.g. "\\[hiring\\]")
    title_exclude        regex; drop results whose title matches (e.g. "\\[for hire\\]")
    read_full            true -> `agent-reach web read` each kept result to get the full
                         text and the page's own publication date. REQUIRED for web
                         results to become leads: search-index dates are never
                         accepted as publication dates (see pipeline.recency).
    max_reads            cap on web-read calls per run (default 30)
    add_current_month    append the current month and year to every query, e.g.
                         "... November 2026" (biases the search towards fresh posts)
    """

    kind = "agent_reach"

    def collect(self) -> Iterable[RawItem]:
        o = self.options
        channel = o.get("channel", "web")
        action = o.get("action", "search")
        check_policy(channel, action)  # fail fast, before any network call
        client = AgentReachClient(self.settings.agent_reach_bin, self.settings.agent_reach_timeout)
        if not client.available():
            raise CollectorError(INSTALL_HINT)
        limit = int(o.get("limit", 10))
        url_contains = [u.lower() for u in o.get("url_contains", [])]
        exclude_hosts = {h.lower().removeprefix("www.") for h in o.get("exclude_hosts", [])}
        inc = re.compile(o["title_include"], re.I) if o.get("title_include") else None
        exc = re.compile(o["title_exclude"], re.I) if o.get("title_exclude") else None
        read_full = bool(o.get("read_full", False)) and channel == "web"
        reads_left = int(o.get("max_reads", 30))
        seen: set[str] = set()
        errors: list[str] = []
        now = datetime.now(timezone.utc)
        cutoff = cutoff_for(self.settings.recency_days, now)
        suffix = now.strftime(" %B %Y") if o.get("add_current_month") else ""

        for q in [f"{q}{suffix}" for q in o.get("queries", [])]:
            try:
                results = client.call(channel, action, q, limit=limit)
            except PolicyViolation:
                raise
            except CollectorError as e:  # one failing query must not stop the others
                errors.append(str(e))
                continue
            fetched_at = datetime.now(timezone.utc)
            for it in results:
                url = it.get("url")
                if not url or url in seen:
                    continue
                if _excluded(url, exclude_hosts):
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
                via = f"agent-reach {channel} {action}"
                # The search result's date comes from the search engine's index
                # (Exa). It may be an index/crawl date, so it is NEVER accepted as
                # the publication date. It is only used to skip page reads for
                # results the index already says are old (a page is never newer
                # than its first indexing).
                index_date = parse_publication_date(it.get("published_at"), fetched_at)
                published, date_source = None, None
                if channel == "github":
                    published, date_source = index_date, "platform_created" if index_date else None
                too_old = index_date is not None and index_date < cutoff
                if read_full and reads_left > 0 and not too_old and date_source is None:
                    reads_left -= 1
                    try:
                        page = client.call("web", "read", url)
                        page_text = (page[0].get("text") or "") if page else ""
                        if is_block_page(page_text):
                            errors.append(f"{_host(url)} blocked the page reader")
                        elif page_text:
                            if len(page_text) > len(text):
                                text = page_text
                            page_date = parse_publication_date(page[0].get("published_at"), datetime.now(timezone.utc))
                            if page_date is not None:  # read from the page's own metadata
                                published, date_source = page_date, "page_published"
                            via += " + web read"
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
                           "query": q, "site": _host(url),
                           "index_date": index_date.isoformat() if index_date else None},
                )
        if errors and not seen:
            raise CollectorError("; ".join(dict.fromkeys(errors))[:500])
