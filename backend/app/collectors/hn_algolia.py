"""Hacker News monthly hiring threads via the public Algolia HN Search API.

API docs: https://hn.algolia.com/api  (free, no key, documented for programmatic use)

Each month the `whoishiring` account posts:
  * "Ask HN: Who is hiring? (Month YYYY)"
  * "Ask HN: Freelancer? Seeking freelancer? (Month YYYY)"
  * "Ask HN: Who wants to be hired? (Month YYYY)"   <- job seekers, never collected

Every *top-level* comment in the first two threads is one hiring post.
In the freelancer thread only comments that start with "SEEKING FREELANCER"
are leads; "SEEKING WORK" comments are other freelancers and are skipped.
"""

from __future__ import annotations

from typing import Iterable

from ..models import RawItem
from .base import Collector, CollectorError, from_unix, html_to_text

API = "https://hn.algolia.com/api/v1"

THREADS = {
    "who_is_hiring": "Ask HN: Who is hiring?",
    "freelancer": "Ask HN: Freelancer? Seeking freelancer?",
}


class HNAlgoliaCollector(Collector):
    kind = "hn_algolia"

    def collect(self) -> Iterable[RawItem]:
        thread_keys = self.options.get("threads", list(THREADS))
        months_back = int(self.options.get("months_back", 1))
        with self.http() as client:
            for key in thread_keys:
                prefix = THREADS[key]
                for story in self._find_threads(client, prefix, months_back):
                    if not self.keywords:
                        yield from self._thread_comments(client, story, key)
                        continue
                    # keywords: Algolia full-text search inside the thread, one query per keyword
                    seen: set[str] = set()
                    for kw, q in self.search_queries():
                        for item in self._thread_comments(client, story, key, query=q):
                            if item.source_id in seen:
                                continue
                            seen.add(item.source_id)
                            item.extra["keyword"] = kw
                            yield item

    def _find_threads(self, client, prefix: str, months_back: int) -> list[dict]:
        r = client.get(
            f"{API}/search_by_date",
            params={"tags": "story,author_whoishiring", "query": prefix, "hitsPerPage": 20},
        )
        if r.status_code != 200:
            raise CollectorError(f"HN Algolia search failed: HTTP {r.status_code}")
        hits = [h for h in r.json().get("hits", []) if (h.get("title") or "").startswith(prefix)]
        hits.sort(key=lambda h: h.get("created_at_i", 0), reverse=True)
        return hits[:months_back]

    def _thread_comments(self, client, story: dict, thread_key: str, query: str = "") -> Iterable[RawItem]:
        story_id = str(story["objectID"])
        page, pages = 0, 1
        while page < pages:
            r = client.get(
                f"{API}/search_by_date",
                params={"tags": f"comment,story_{story_id}", "hitsPerPage": 1000, "page": page,
                        **({"query": query} if query else {})},
            )
            if r.status_code != 200:
                raise CollectorError(f"HN Algolia comments failed: HTTP {r.status_code}")
            data = r.json()
            pages = int(data.get("nbPages", 1))
            for c in data.get("hits", []):
                if str(c.get("parent_id")) != story_id:
                    continue  # replies to a post, not a post
                text = html_to_text(c.get("comment_text"))
                if not text:
                    continue
                if thread_key == "freelancer" and not text.upper().startswith("SEEKING FREELANCER"):
                    continue
                first_line = text.splitlines()[0][:200]
                yield RawItem(
                    source=self.name,
                    source_id=str(c["objectID"]),
                    url=f"https://news.ycombinator.com/item?id={c['objectID']}",
                    title=first_line,
                    text=text,
                    author=c.get("author"),
                    posted_at=from_unix(c.get("created_at_i")),
                    date_source="platform_created",
                    extra={"thread": story.get("title"), "thread_id": story_id, "thread_kind": thread_key},
                )
            page += 1
