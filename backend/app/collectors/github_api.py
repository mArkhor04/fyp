"""GitHub issues that ask for paid / outside development help.

Uses the documented GitHub REST search API
(https://docs.github.com/en/rest/search/search#search-issues-and-pull-requests).
Unauthenticated: 10 search requests/minute; with GITHUB_TOKEN: 30/minute.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable

from ..models import RawItem
from .base import Collector, CollectorError, parse_iso

API = "https://api.github.com"

DEFAULT_QUERIES = [
    '"looking for a developer" is:issue is:open',
    '"hire a developer" is:issue is:open',
    'label:bounty is:issue is:open',
    '"paid" "help wanted" is:issue is:open',
]


class GitHubIssuesCollector(Collector):
    kind = "github_issues"

    def collect(self) -> Iterable[RawItem]:
        queries = self.options.get("queries", DEFAULT_QUERIES)
        # Coarse server-side pre-filter (date granularity); the exact window is
        # enforced afterwards by pipeline.recency for every item.
        since = (datetime.now(timezone.utc) - timedelta(days=self.settings.recency_days)).date().isoformat()
        per_page = int(self.options.get("per_page", 50))
        with self.http() as client:
            client.headers["Accept"] = "application/vnd.github+json"
            if self.settings.github_token:
                client.headers["Authorization"] = f"Bearer {self.settings.github_token}"
            for q in queries:
                r = client.get(
                    f"{API}/search/issues",
                    params={"q": f"{q} created:>={since}", "sort": "created", "order": "desc", "per_page": per_page},
                )
                if r.status_code in (403, 429):
                    raise CollectorError("GitHub search rate limit reached; set GITHUB_TOKEN")
                if r.status_code != 200:
                    raise CollectorError(f"GitHub search failed: HTTP {r.status_code}")
                for it in r.json().get("items", []):
                    if "pull_request" in it:
                        continue
                    yield RawItem(
                        source=self.name,
                        source_id=str(it["id"]),
                        url=it.get("html_url"),
                        title=it.get("title") or "",
                        text=it.get("body") or "",
                        author=(it.get("user") or {}).get("login"),
                        posted_at=parse_iso(it.get("created_at")),   # never updated_at
                        date_source="platform_created",
                        extra={"repo": it.get("repository_url", "").removeprefix(f"{API}/repos/"),
                               "labels": [lb.get("name") for lb in it.get("labels", [])],
                               "query": q},
                    )
