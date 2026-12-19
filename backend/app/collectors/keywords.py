"""User-chosen collection keywords: validation, per-platform query building, run plan.

A keyword is what the user types in the dashboard before "Run collection" ("react native
app", "power bi dashboard", ...). With keywords, every source that can SEARCH builds its
queries from them in the format its platform understands; the source's built-in queries
from config/sources.yaml are not used for that run. Sources that cannot search (they read
a fixed board or feed) keep only posts that contain a keyword and say so in the plan.
With no keywords, every source runs its built-in queries exactly as before.

What each route can really do (verified against Agent-Reach v1.6.1 and the native APIs):

  route                              keywords      how
  Agent-Reach web search (Exa)       search        natural-language query
  Agent-Reach LinkedIn posts (Exa)   search        site:linkedin.com/posts/ + query + since date
  Agent-Reach X public-web (Exa)     search        Agent-Reach adds (site:x.com OR site:twitter.com)
  Agent-Reach X live (OpenCLI)       search        X search operators: "kw" (looking OR hiring ...) since:
  Agent-Reach Reddit / Facebook      search        public-web (Exa) scoped to the site
  Agent-Reach V2EX node              filter only   V2EX has no search action (hot / node / read / user)
  Exa API (LinkedIn posts)           search        Exa /search with includeDomains linkedin.com/posts
  Hacker News (Algolia)              search        full-text search INSIDE the monthly hiring threads
  GitHub issues                      search        GitHub issue search syntax
  Reddit official API                search        /r/{sub}/search?restrict_sr=1&sort=new per subreddit
  RSS feed                           filter only   a feed is a fixed list
"""

from __future__ import annotations

import re
from typing import Any, Optional

MAX_KEYWORDS = 10
MIN_LEN, MAX_LEN = 2, 100

# A keyword that already says who wants what ("looking for a react developer") is used as
# typed; a bare topic ("react native app") gets the platform's buyer phrasing around it, so
# the search finds people asking for the work, not articles about the topic.
INTENT_RE = re.compile(
    r"\b(looking\s+for|hiring|hire|need(?:s|ed)?|seeking|wanted|rfp|request\s+for\s+(?:proposals?|quotes?)"
    r"|in\s+search\s+(?:of|for)|recommend|outsourc\w*|contract(?:or)?s?|freelancers?\s+wanted|\[\s*hiring\s*\])",
    re.I)


class KeywordError(ValueError):
    """Invalid keyword list (empty entry, duplicate, too long, too many)."""


def clean(keyword: Any) -> str:
    """Trim, collapse whitespace, drop double quotes (they would break platform query syntax)."""
    return re.sub(r"\s+", " ", str(keyword if keyword is not None else "").replace('"', " ")).strip()


def key(keyword: str) -> str:
    """Comparison key: duplicates differ only in case or spacing."""
    return clean(keyword).casefold()


def validate_keywords(raw: Optional[list[Any]]) -> list[str]:
    """Cleaned keywords in the user's order. Raises KeywordError for an empty entry, a
    duplicate (case/spacing-insensitive), a keyword over MAX_LEN or more than MAX_KEYWORDS."""
    if not raw:
        return []
    out: list[str] = []
    seen: dict[str, str] = {}
    for i, k in enumerate(raw, 1):
        kw = clean(k)
        if not kw:
            raise KeywordError(f"keyword {i} is empty")
        if len(kw) < MIN_LEN:
            raise KeywordError(f"keyword '{kw}' is too short (at least {MIN_LEN} characters)")
        if len(kw) > MAX_LEN:
            raise KeywordError(f"keyword '{kw[:30]}...' is too long (at most {MAX_LEN} characters)")
        if key(kw) in seen:
            raise KeywordError(f"duplicate keyword '{kw}' (same as '{seen[key(kw)]}')")
        seen[key(kw)] = kw
        out.append(kw)
    if len(out) > MAX_KEYWORDS:
        raise KeywordError(f"at most {MAX_KEYWORDS} keywords per run ({len(out)} given)")
    return out


def _intent(kw: str, template: str) -> str:
    return kw if INTENT_RE.search(kw) else template.format(kw=kw)


_STOP = {"a", "an", "the", "for", "to", "of", "our", "my", "we", "i", "us", "someone", "somebody", "who",
         "can", "with", "and", "in", "on", "is", "are", "be", "help", "please"}


def core_terms(kw: str) -> str:
    """For keyword-index search engines that require EVERY word (Algolia, Reddit, GitHub):
    drop buyer phrasing and stop words. "looking for a Power BI consultant" -> "Power BI consultant"."""
    rest = INTENT_RE.sub(" ", kw)
    words = [w for w in re.split(r"\s+", rest) if w and w.casefold().strip(".,!?:;()") not in _STOP]
    return " ".join(words) or kw


def route(kind: str, options: dict) -> str:
    """Name of the search route a source uses (keys of ROUTES)."""
    o = options or {}
    if kind == "agent_reach":
        channel, action, backend = o.get("channel", "web"), o.get("action", "search"), o.get("backend")
        if channel == "v2ex":
            return "v2ex_node"
        if channel == "web":
            return "linkedin_posts" if o.get("linkedin_posts") else "web"
        if channel == "twitter":
            return "x_live" if backend == "opencli" else "x_public"
        return f"{channel}_public"            # reddit_public / facebook_public
    return kind                               # exa_search, hn_algolia, github_issues, reddit_api, rss


# mode: search = keywords drive the platform's own search; filter = the source cannot search,
# collected posts are kept only when they contain a keyword.
ROUTES: dict[str, dict[str, str]] = {
    "web": {"mode": "search", "how": "Exa web search via Agent-Reach; each keyword becomes a query phrased "
            "as a request for that work"},
    "linkedin_posts": {"mode": "search", "how": "Exa search via Agent-Reach scoped to site:linkedin.com/posts/, "
                       "published since the window start"},
    "x_public": {"mode": "search", "how": "Exa search via Agent-Reach scoped to x.com / twitter.com",
                 "limitation": "Search-index results; X often returns few usable posts this way"},
    "x_live": {"mode": "search", "how": "X's own search through your connected account (OpenCLI) with "
               "since:/until: dates"},
    "reddit_public": {"mode": "search", "how": "Exa search via Agent-Reach scoped to reddit.com/r/",
                      "limitation": "Only search-index dates: the recency filter rejects these results"},
    "facebook_public": {"mode": "search", "how": "Exa search via Agent-Reach scoped to facebook.com",
                        "limitation": "Only search-index dates: the recency filter rejects these results"},
    "v2ex_node": {"mode": "filter", "how": "Reads the latest posts of the V2EX board, then keeps only posts "
                  "that contain a keyword",
                  "limitation": "Agent-Reach's V2EX channel has no search (only hot / node / read / user); "
                                "posts are mostly in Chinese, so English keywords match few posts"},
    "exa_search": {"mode": "search", "how": "Exa Search API (your key) limited to linkedin.com/posts, "
                   "date-filtered by Exa"},
    "hn_algolia": {"mode": "search", "how": "Algolia full-text search for the keyword's main terms inside the "
                   "latest 'Who is hiring?' and 'Freelancer?' threads",
                   "limitation": "Algolia requires every word of a keyword to appear, so long phrases match "
                                 "few comments: prefer short keywords (e.g. 'react native')"},
    "github_issues": {"mode": "search", "how": "GitHub issue search: the keyword's main terms + bounty label, "
                      "and + 'looking for'",
                      "limitation": "10 searches/minute without GITHUB_TOKEN (2 searches per keyword)"},
    "reddit_api": {"mode": "search", "how": "Reddit search for the keyword's main terms inside each subreddit "
                   "(newest first); [Hiring] posts only"},
    "rss": {"mode": "filter", "how": "Reads the feed, then keeps only entries that contain a keyword",
            "limitation": "A feed is a fixed list; it cannot be searched"},
}


def keyword_queries(kind: str, options: dict, keywords: list[str]) -> list[tuple[str, str]]:
    """[(keyword, query)] in the platform's format. Empty for filter-only routes."""
    r = route(kind, options)
    out: list[tuple[str, str]] = []
    for kw in keywords:
        if r in ("web",):
            qs = [_intent(kw, "client looking for a freelancer or agency for {kw} - paid project")]
        elif r in ("linkedin_posts", "exa_search", "x_public", "facebook_public"):
            qs = [_intent(kw, "looking for a freelancer or agency for {kw}")]
        elif r == "x_live":
            qs = [f'"{core_terms(kw)}" ("looking for" OR hiring OR "need someone")']
        elif r == "reddit_public":
            qs = [f"[Hiring] {core_terms(kw)}"]
        elif r == "github_issues":
            t = core_terms(kw)
            qs = [f"{t} label:bounty is:issue is:open", f'{t} "looking for" is:issue is:open']
        elif r in ("hn_algolia", "reddit_api"):
            qs = [core_terms(kw)]
        else:                                   # v2ex_node, rss: no search
            qs = []
        out.extend((kw, q) for q in qs)
    return out


def _words(kw: str) -> list[str]:
    return [w for w in re.split(r"\W+", kw.casefold()) if w]


def _has_word(w: str, low: str) -> bool:
    """Latin-script words must start at a word boundary ("ai" does not match "said");
    CJK and other scripts written without spaces match as plain substrings."""
    if w.isascii():
        return re.search(r"(?<!\w)" + re.escape(w), low) is not None
    return w in low


def matching_keywords(text: str, keywords: list[str]) -> list[str]:
    """Keywords whose main terms (core_terms) all occur in `text` (any order, case-insensitive,
    at word starts), used by filter-only sources."""
    low = (text or "").casefold()
    hits = []
    for kw in keywords:
        words = _words(core_terms(kw))
        if words and all(_has_word(w, low) for w in words):
            hits.append(kw)
    return hits


def plan_for(kind: str, options: dict, keywords: list[str]) -> dict:
    """What one source will do with the keywords: mode, explanation, limitation, the exact
    queries it will send (search) or the built-in queries (no keywords)."""
    r = route(kind, options)
    info = ROUTES.get(r, {"mode": "none", "how": "This source does not use keywords"})
    base = {"route": r, "keyword_mode": info["mode"], "how": info["how"], "limitation": info.get("limitation")}
    if not keywords:
        builtin = list((options or {}).get("queries") or [])
        return {**base, "uses": "built_in", "queries": builtin}
    if info["mode"] == "search":
        return {**base, "uses": "keywords", "queries": [q for _, q in keyword_queries(kind, options, keywords)]}
    if info["mode"] == "filter":
        return {**base, "uses": "keyword_filter", "queries": [], "filter": keywords}
    return {**base, "uses": "built_in", "queries": list((options or {}).get("queries") or [])}


def default_keywords(sources_file) -> list[str]:
    """`default_keywords:` from config/sources.yaml (topics of the built-in queries)."""
    import yaml

    try:
        with open(sources_file, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        return validate_keywords(data.get("default_keywords") or [])
    except (OSError, KeywordError):
        return []


# ---- history (keyword_history collection + the last run's list in app_settings) ----------

LAST_ID = "collection_keywords"


def remember(db, keywords: list[str], now) -> None:
    """Record a run's keywords: per-keyword use count + last use, and the run's full list
    (also an empty list: the user chose the built-in queries)."""
    for kw in keywords:
        db.keyword_history.update_one({"key": key(kw)}, {"$set": {"key": key(kw), "keyword": kw, "last_used": now},
                                                         "$inc": {"uses": 1}}, upsert=True)
    db.app_settings.update_one({"_id": LAST_ID}, {"$set": {"keywords": keywords, "updated_at": now}}, upsert=True)


def last_used(db) -> Optional[list[str]]:
    """The previous run's keywords; None if no run chose keywords yet."""
    doc = db.app_settings.find_one({"_id": LAST_ID})
    return list(doc.get("keywords") or []) if doc else None


def history(db, limit: int = 30) -> list[dict]:
    rows = db.keyword_history.find({}, {"_id": 0}).sort("last_used", -1).limit(limit)
    return [{"keyword": r["keyword"], "uses": r.get("uses", 0), "last_used": r.get("last_used")} for r in rows]


def forget(db, keyword: str) -> bool:
    return db.keyword_history.delete_one({"key": key(keyword)}).deleted_count > 0
