"""Exa Search API with your own key - higher-volume discovery of public LinkedIn posts.

Why this exists: Agent-Reach v1.6.1 searches through Exa's free *keyless* hosted
MCP endpoint (hard-coded in agent_reach/channels/web.py). That endpoint is
heavily rate-limited (in tests: one search, then "You've hit Exa's free MCP rate
limit. Create a free Exa account..." and Agent-Reach paused web search for ~1 h),
and Agent-Reach offers no setting for an Exa key. With your own key, Exa's
documented Search API (https://exa.ai/docs/reference/search) allows
  * includeDomains with a path prefix   -> only linkedin.com/posts
  * startPublishedDate                  -> server-side date pre-filter
  * numResults up to 100 per request    (Exa bills results above 10)

Compliance: Exa returns pages from its own index. LinkedIn is not contacted, no
LinkedIn account or cookie is used, nothing is bypassed.

Dates: the publication time comes from the post's LinkedIn activity id
(snowflake, exact, `platform_id`). Exa's own publishedDate (parsed from page
content) is used only as the server-side pre-filter, never as the stored date.
Results without an activity id get no date and are rejected by the recency gate.
"""

from __future__ import annotations

import time
from typing import Iterable

import httpx

from ..models import RawItem
from .agent_reach import linkedin_activity_time
from .base import Collector, CollectorError


class ExaSearchCollector(Collector):
    """sources.yaml options
    ---------------------
    queries          list of search phrases (what a client would write)
    include_domains  default ["linkedin.com/posts"] (host + path prefix)
    num_results      results per query (default 25, max 100; Exa bills above 10)
    max_characters   post text returned per result (default 3000)
    search_type      Exa search type (default "auto")
    delay_seconds    pause between queries (default 1.0)
    """

    kind = "exa_search"

    def collect(self) -> Iterable[RawItem]:
        s, o = self.settings, self.options
        if not s.exa_api_key:
            raise CollectorError("EXA_API_KEY is not set in backend/.env (free key at https://dashboard.exa.ai)")
        domains = o.get("include_domains") or ["linkedin.com/posts"]
        num = max(1, min(int(o.get("num_results", 25)), 100))
        start = self.earliest().strftime("%Y-%m-%dT%H:%M:%S.000Z")
        seen: set[str] = set()
        errors: list[str] = []
        with self.http() as client:
            client.headers["Authorization"] = f"Bearer {s.exa_api_key}"
            for qi, (kw, q) in enumerate(self.search_queries()):
                if qi:
                    time.sleep(float(o.get("delay_seconds", 1.0)))
                body = {"query": q, "type": o.get("search_type", "auto"), "numResults": num,
                        "includeDomains": domains, "startPublishedDate": start,
                        "contents": {"text": {"maxCharacters": int(o.get("max_characters", 3000))}}}
                try:
                    r = client.post(f"{s.exa_base_url.rstrip('/')}/search", json=body)
                except httpx.HTTPError as exc:
                    errors.append(f"Exa network error: {exc}")
                    continue
                if r.status_code in (401, 403):
                    raise CollectorError(f"Exa rejected EXA_API_KEY (HTTP {r.status_code})")
                if r.status_code == 402:
                    raise CollectorError("Exa account is out of credits (HTTP 402)")
                if r.status_code == 429:
                    errors.append("Exa rate limit reached (HTTP 429)")
                    break
                if r.status_code != 200:
                    errors.append(f"Exa search failed: HTTP {r.status_code} {r.text[:200]}")
                    continue
                for it in r.json().get("results", []) or []:
                    url = (it.get("url") or "").strip()
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    published = linkedin_activity_time(url)
                    yield RawItem(
                        source=self.name, source_id=url, url=url,
                        title=(it.get("title") or "").strip() or url,
                        text=(it.get("text") or "")[:20000],
                        author=it.get("author"),
                        posted_at=published,
                        date_source="platform_id" if published else None,
                        extra={"collected_via": "exa search api", "query": q, "site": "linkedin.com",
                               **({"keyword": kw} if kw else {}),
                               "index_date": it.get("publishedDate"), "platform": "linkedin"},
                    )
        if errors and not seen:
            raise CollectorError("; ".join(dict.fromkeys(errors))[:500])
