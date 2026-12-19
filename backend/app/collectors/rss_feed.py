"""Generic RSS/Atom collector for public tender / RFP portals and job boards
that publish a feed for subscribers.

A feed is only added to sources.yaml after its terms have been checked and
recorded in docs/05-lead-source-compliance.md (column "Terms checked").
"""

from __future__ import annotations

import calendar
import re
from datetime import datetime, timezone
from typing import Iterable

import feedparser

from ..models import RawItem
from .base import Collector, CollectorError, html_to_text


class RSSCollector(Collector):
    kind = "rss"

    def collect(self) -> Iterable[RawItem]:
        url = self.options.get("url")
        if not url:
            raise CollectorError(f"source {self.name}: 'url' option is required")
        include = [re.compile(p, re.I) for p in self.options.get("include", [])]
        with self.http() as client:
            r = client.get(url)
        if r.status_code != 200:
            raise CollectorError(f"feed {url} failed: HTTP {r.status_code}")
        feed = feedparser.parse(r.content)
        for e in feed.entries:
            title = e.get("title", "")
            text = html_to_text(e.get("summary") or e.get("description") or "")
            if include and not any(p.search(f"{title}\n{text}") for p in include):
                continue
            hits = self.keyword_filter(f"{title}\n{text}")   # a feed cannot be searched: filter
            if hits == []:
                continue
            # Publication time only. <updated> / <lastBuildDate> describe edits, not
            # publication, so an entry with only an updated time stays undated and
            # is rejected by the recency gate.
            ts = e.get("published_parsed")
            posted = datetime.fromtimestamp(calendar.timegm(ts), tz=timezone.utc) if ts else None
            yield RawItem(
                source=self.name,
                source_id=e.get("id") or e.get("link") or title,
                url=e.get("link"),
                title=title,
                text=text,
                author=e.get("author"),
                posted_at=posted,
                date_source="feed_published" if posted else None,
                extra={"feed": url, **({"keywords_matched": hits} if hits else {})},
            )
