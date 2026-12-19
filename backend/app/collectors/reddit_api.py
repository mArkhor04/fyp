"""Reddit hiring communities via the *official* Reddit Data API (OAuth).

Uses application-only OAuth (client_credentials) with a free "script" app
registered at https://www.reddit.com/prefs/apps. Reddit's Data API terms
require OAuth, a descriptive User-Agent, and respecting rate limits
(currently 100 queries/minute per OAuth client for free access).

We deliberately do NOT use Agent-Reach's reddit channel: it drives a
logged-in browser session (OpenCLI), which is not the documented API.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Iterable

from ..models import RawItem
from .base import Collector, CollectorError, from_unix

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API = "https://oauth.reddit.com"

DEFAULT_SUBS = ["forhire", "hiring", "jobbit", "freelance_forhire"]
HIRING_RE = re.compile(r"\[\s*hiring\s*\]", re.I)
NOT_HIRING_RE = re.compile(r"\[\s*for\s*hire\s*\]", re.I)


class RedditAPICollector(Collector):
    kind = "reddit_api"

    def collect(self) -> Iterable[RawItem]:
        s = self.settings
        if not (s.reddit_client_id and s.reddit_client_secret):
            raise CollectorError("REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET not set; register a free script app")
        subs = self.options.get("subreddits", DEFAULT_SUBS)
        limit = int(self.options.get("limit", 100))
        ua = f"{s.user_agent} by u/{s.reddit_username or 'unknown'}"
        with self.http() as client:
            client.headers["User-Agent"] = ua
            token = self._token(client)
            client.headers["Authorization"] = f"bearer {token}"
            seen: set[str] = set()
            for sub in subs:
                if not self.keywords:
                    yield from self._subreddit(client, sub, limit)
                    time.sleep(float(self.options.get("delay_seconds", 1.0)))  # stay well under rate limit
                    continue
                for kw, q in self.search_queries():   # Reddit search inside the subreddit, newest first
                    for item in self._subreddit(client, sub, limit, query=q):
                        if item.source_id not in seen:
                            seen.add(item.source_id)
                            item.extra["keyword"] = kw
                            yield item
                    time.sleep(float(self.options.get("delay_seconds", 1.0)))

    def _token(self, client) -> str:
        r = client.post(
            TOKEN_URL,
            data={"grant_type": "client_credentials"},
            auth=(self.settings.reddit_client_id, self.settings.reddit_client_secret),
        )
        if r.status_code != 200 or "access_token" not in r.json():
            raise CollectorError(f"Reddit OAuth failed: HTTP {r.status_code}")
        return r.json()["access_token"]

    def _subreddit(self, client, sub: str, limit: int, query: str = "") -> Iterable[RawItem]:
        if query:
            days = (datetime.now(timezone.utc) - self.earliest()).days
            t = "day" if days < 1 else "week" if days <= 7 else "month" if days <= 31 else "year"
            r = client.get(f"{API}/r/{sub}/search", params={"q": query, "restrict_sr": 1, "sort": "new", "t": t,
                                                           "limit": min(limit, 100), "raw_json": 1})
        else:
            r = client.get(f"{API}/r/{sub}/new", params={"limit": min(limit, 100), "raw_json": 1})
        if r.status_code == 429:
            raise CollectorError("Reddit rate limit reached")
        if r.status_code != 200:
            raise CollectorError(f"Reddit r/{sub} failed: HTTP {r.status_code}")
        for child in r.json().get("data", {}).get("children", []):
            d = child.get("data", {})
            title = d.get("title") or ""
            flair = d.get("link_flair_text") or ""
            is_hiring = HIRING_RE.search(title) or flair.lower() == "hiring"
            if not is_hiring or NOT_HIRING_RE.search(title):
                continue
            if d.get("removed_by_category") or d.get("author") in (None, "[deleted]"):
                continue
            yield RawItem(
                source=self.name,
                source_id=d["id"],
                url=f"https://www.reddit.com{d.get('permalink', '')}",
                title=title,
                text=d.get("selftext") or "",
                author=d.get("author"),
                posted_at=from_unix(d.get("created_utc")),   # creation, not d["edited"]
                date_source="platform_created",
                extra={"subreddit": sub, "flair": flair},
            )
