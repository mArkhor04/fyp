"""Lead-source catalogue: what can be collected, from where, and what it needs.

Built at request time from
  * the INSTALLED Agent-Reach (`agent-reach channels` + `agent-reach doctor`),
  * config/sources.yaml (configured lead sources, incl. native API collectors),
  * the compliance policy in agent_reach.py,
so the dashboard's source picker always matches what the backend can really run.

Per-channel assessment below was verified against Agent-Reach v1.6.1
(agent_reach/channels/*.py, runtime/public_web.py) and live calls on 2026-12-12.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from ..config import Settings
from .agent_reach import ALLOWED_CHANNELS, BLOCKED_CHANNELS, AgentReachClient
from .base import CollectorError

log = logging.getLogger(__name__)

# What each Agent-Reach channel offers for *client lead discovery*.
# auth: what Agent-Reach needs for that channel; lead_use: how this app uses it.
CHANNEL_ASSESSMENT: dict[str, dict[str, str]] = {
    "web": {"lead_use": "lead_source", "auth": "none",
            "access": "Exa hosted search (mcp.exa.ai, no key) + Jina Reader (r.jina.ai, no key)",
            "limits": "Exa's free hosted tier is rate-limited; Agent-Reach pauses Exa ~2 min after a failure",
            "dates": "Only dates Jina reads from the page itself are accepted; Exa result dates are not"},
    "reddit": {"lead_use": "lead_source", "auth": "none for --backend public-web; the default backend "
               "(opencli) needs `agent-reach login reddit` in a browser - blocked by policy",
               "access": "public-web: Exa search scoped to site:reddit.com/r/ (Reddit is not contacted)",
               "limits": "Exa rate limit",
               "dates": "Search-index dates only -> results are REJECTED by the recency gate. "
                        "For dated Reddit posts use the native `reddit_hiring` source (official API keys)"},
    "twitter": {"lead_use": "lead_source", "auth": "none for public search",
                "access": "public-web: Exa search scoped to site:x.com / twitter.com",
                "limits": "Exa rate limit; often returns no usable results",
                "dates": "Exact creation time decoded from the post id (snowflake) - accepted"},
    "facebook": {"lead_use": "lead_source", "auth": "none for --backend public-web; opencli needs "
                 "`agent-reach login facebook` (browser session) - blocked by policy",
                 "access": "public-web: Exa search scoped to site:facebook.com",
                 "limits": "Exa rate limit; few public posts are indexed",
                 "dates": "Search-index dates only -> results are REJECTED by the recency gate"},
    "v2ex": {"lead_use": "lead_source", "auth": "none",
             "access": "V2EX public API (www.v2ex.com/api); node 'outsourcing' = project outsourcing board",
             "limits": "V2EX API is rate-limited per IP (about 120 requests/hour)",
             "dates": "Topic creation time from the API - accepted. Posts are mostly Chinese"},
    "github": {"lead_use": "not_applicable", "auth": "none (optional GITHUB_TOKEN / `agent-reach configure github-token`)",
               "access": "`github search` searches repositories only",
               "limits": "GitHub API rate limits",
               "dates": "-",
               "why": "Repository search finds code, not hiring posts. The native `github_paid_issues` "
                      "source searches issues instead"},
    "youtube": {"lead_use": "not_applicable", "auth": "none (transcribe needs a Groq or OpenAI key)",
                "access": "yt-dlp", "limits": "-", "dates": "-",
                "why": "Videos and subtitles, not hiring posts"},
    "bilibili": {"lead_use": "not_applicable", "auth": "`agent-reach login bilibili`",
                 "access": "bili-cli", "limits": "-", "dates": "-", "why": "Chinese video site, not hiring posts"},
    "xueqiu": {"lead_use": "not_applicable", "auth": "browser login for some actions",
               "access": "stock quotes / posts", "limits": "-", "dates": "-", "why": "Stock-market community"},
    "xiaoyuzhou": {"lead_use": "not_applicable", "auth": "Groq or OpenAI key (`agent-reach configure groq-key`)",
                   "access": "podcast transcription (Whisper)", "limits": "Whisper quota", "dates": "-",
                   "why": "Podcast transcription, not hiring posts"},
    "instagram": {"lead_use": "blocked", "auth": "`agent-reach login instagram` (browser session)",
                  "access": "opencli", "limits": "-", "dates": "-", "why": BLOCKED_CHANNELS["instagram"]},
    "linkedin": {"lead_use": "not_applicable", "auth": "public posts require no sign-in",
                 "access": "dedicated channel searches jobs; public posts use Agent-Reach web search",
                 "limits": "-", "dates": "-", "why": BLOCKED_CHANNELS["linkedin"]},
    "xiaohongshu": {"lead_use": "blocked", "auth": "`agent-reach login xiaohongshu` (browser session)",
                    "access": "opencli", "limits": "-", "dates": "-", "why": BLOCKED_CHANNELS["xiaohongshu"]},
    "boss": {"lead_use": "blocked", "auth": "`agent-reach login boss` (browser session)",
             "access": "opencli / boss-agent-cli", "limits": "-", "dates": "-", "why": BLOCKED_CHANNELS["boss"]},
}

NATIVE_INFO: dict[str, dict[str, str]] = {
    "exa_search": {"label": "LinkedIn posts (Exa API)", "auth": "EXA_API_KEY (your own free Exa account)",
                   "access": "Exa Search API, includeDomains linkedin.com/posts; LinkedIn is not contacted",
                   "dates": "LinkedIn activity-id timestamp - accepted"},
    "hn_algolia": {"label": "Hacker News hiring threads", "auth": "none",
                   "access": "HN Algolia API (Agent-Reach has no Hacker News channel)",
                   "dates": "Comment creation time - accepted"},
    "github_issues": {"label": "GitHub paid issues", "auth": "none (GITHUB_TOKEN optional, raises limit)",
                      "access": "GitHub REST issue search (Agent-Reach's github search covers repositories only)",
                      "dates": "Issue creation time - accepted"},
    "reddit_api": {"label": "Reddit (official API)", "auth": "REDDIT_CLIENT_ID + REDDIT_CLIENT_SECRET (+ REDDIT_USERNAME)",
                   "access": "Reddit Data API, OAuth client credentials",
                   "dates": "created_utc - accepted"},
    "rss": {"label": "RSS / Atom feed", "auth": "feed URL in sources.yaml",
            "access": "public feed", "dates": "<published> only - accepted"},
}

_CACHE: dict[str, Any] = {}
_LOCK = threading.Lock()
CACHE_SECONDS = 300


def agent_reach_inventory(settings: Settings, client: Optional[AgentReachClient] = None,
                          refresh: bool = False) -> dict:
    """{installed, path, channels: {name: {...from `channels`}}, doctor: {name: status}, error}."""
    key = f"{settings.agent_reach_bin}"
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and not refresh and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
    client = client or AgentReachClient(settings.agent_reach_bin, min(settings.agent_reach_timeout, 60))
    inv: dict[str, Any] = {"installed": client.available(), "path": client.path(), "channels": {},
                           "doctor": {}, "version": None, "error": None}
    if inv["installed"]:
        try:
            ch = client.meta("channels")
            inv["channels"] = {c["name"]: c for c in ch.get("channels", [])}
            doc = client.meta("doctor")
            res = doc.get("result") or {}
            inv["version"] = res.get("version")
            inv["doctor"] = {c["channel"]: {"status": c.get("status"), "problems": c.get("problems") or []}
                             for c in res.get("channels", [])}
        except CollectorError as exc:
            inv["error"] = str(exc)
            log.warning("agent-reach inventory failed: %s", exc)
    with _LOCK:
        _CACHE[key] = (time.monotonic(), inv)
    return inv


def _native_status(src: dict, settings: Settings) -> tuple[str, list[str]]:
    kind = src["kind"]
    if kind == "exa_search" and not settings.exa_api_key:
        return "needs_credentials", ["set EXA_API_KEY in backend/.env (free key: dashboard.exa.ai)"]
    if kind == "reddit_api" and not (settings.reddit_client_id and settings.reddit_client_secret):
        return "needs_credentials", ["set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET in backend/.env"]
    url = (src.get("options") or {}).get("url") or ""
    if kind == "rss" and (not url or "example.org" in url or "example.com" in url):
        return "needs_setup", ["set a real feed URL in config/sources.yaml (options.url)"]
    return "ready", []


def _agent_reach_status(src: dict, inv: dict) -> tuple[str, list[str]]:
    o = src.get("options") or {}
    channel, action, backend = o.get("channel", "web"), o.get("action", "search"), o.get("backend")
    if not inv["installed"]:
        return "not_installed", ["agent-reach is not installed in the backend's Python environment"]
    if inv.get("error"):
        return "error", [inv["error"]]
    if channel not in inv["channels"]:
        return "unsupported", [f"the installed Agent-Reach has no '{channel}' channel"]
    acts = {a["name"]: a for a in inv["channels"][channel].get("actions", [])}
    if action not in acts:
        return "unsupported", [f"Agent-Reach '{channel}' has no '{action}' action"]
    from .agent_reach import PolicyViolation, check_policy

    try:
        check_policy(channel, action, backend)
    except PolicyViolation as exc:
        return "blocked", [str(exc)]
    if backend == "public-web" and not acts[action].get("public_web"):
        return "unsupported", [f"'{channel} {action}' has no public-web route in this Agent-Reach version"]
    if backend == "opencli" and "opencli" not in acts[action].get("backends", []):
        return "unsupported", [f"'{channel} {action}' has no OpenCLI route in this Agent-Reach version"]
    doc = inv["doctor"].get(channel) or {}
    if backend == "opencli" and doc.get("status") in {"not_added", "needs_setup"}:
        return "needs_setup", ["Open Sources & compliance and sign in to X through Agent-Reach.",
                               *doc.get("problems", [])]
    # public-web routes run without `agent-reach add`; doctor's not_added is irrelevant for them
    if backend != "public-web" and doc.get("status") == "needs_setup":
        return "needs_setup", doc.get("problems") or [f"run `agent-reach add {channel}`"]
    return "ready", []


def lead_sources(settings: Settings, refresh: bool = False) -> dict:
    """Everything the dashboard's source picker shows (selectable or not)."""
    from . import KINDS, load_sources

    inv = agent_reach_inventory(settings, refresh=refresh)
    out, used_channels = [], set()
    for src in load_sources(settings.sources_file):
        kind, o = src["kind"], src.get("options") or {}
        entry: dict[str, Any] = {"id": src["name"], "kind": kind, "default_selected": bool(src.get("enabled")),
                                 "label": src.get("label") or src["name"], "description": src.get("description", "")}
        if kind not in KINDS:
            entry.update(status="unsupported", problems=[f"unknown collector kind '{kind}'"], provider="?")
        elif kind == "agent_reach":
            channel = o.get("channel", "web")
            used_channels.add(channel)
            info = CHANNEL_ASSESSMENT.get(channel, {})
            if o.get("linkedin_posts"):
                info = {"auth": "none", "access": "Agent-Reach web search scoped to public LinkedIn posts",
                        "limits": "Coverage depends on the public index",
                        "dates": "Decoded from the LinkedIn activity ID"}
            elif channel == "twitter" and o.get("backend") == "opencli":
                info = {**info, "auth": "Sign in to X in the Agent-Reach browser",
                        "access": "Agent-Reach OpenCLI search on X",
                        "limits": "Requires a local backend with an interactive desktop"}
            status, problems = _agent_reach_status(src, inv)
            entry.update(provider="agent_reach", channel=channel, action=o.get("action", "search"),
                         backend=o.get("backend"), status=status, problems=problems,
                         auth=info.get("auth", "?"), access=info.get("access", ""),
                         limits=info.get("limits", ""), dates=info.get("dates", ""))
        else:
            info = NATIVE_INFO.get(kind, {})
            status, problems = _native_status(src, settings)
            entry.update(provider="native", status=status, problems=problems, auth=info.get("auth", ""),
                         access=info.get("access", ""), dates=info.get("dates", ""))
        entry["selectable"] = entry["status"] == "ready"
        out.append(entry)

    # Agent-Reach channels without a configured lead source: listed for transparency.
    others = []
    for name, ch in inv["channels"].items():
        if name in used_channels:
            continue
        info = CHANNEL_ASSESSMENT.get(name)
        others.append({
            "channel": name, "level": ch.get("level"),
            "status": (info or {}).get("lead_use", "unreviewed"),
            "why": (info or {}).get("why") or ("not reviewed for compliance; not used" if not info else ""),
            "auth": (info or {}).get("auth", "?"),
            "doctor": (inv["doctor"].get(name) or {}).get("status"),
        })
    return {"agent_reach": {"installed": inv["installed"], "path": inv["path"], "version": inv["version"],
                            "error": inv["error"]},
            "sources": out, "other_agent_reach_channels": others,
            "policy": {"allowed": {k: {"actions": sorted(v["actions"]), "backend": v["backend"],
                                       "alternate_backends": sorted(v.get("alternate_backends", ())), "why": v["why"]}
                                   for k, v in ALLOWED_CHANNELS.items()},
                       "blocked": BLOCKED_CHANNELS}}
