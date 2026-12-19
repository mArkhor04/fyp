"""Collector interface and helpers."""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import httpx

from ..config import Settings
from ..models import RawItem


class CollectorError(RuntimeError):
    """A source could not be collected (network, auth, policy...)."""


class Collector(ABC):
    """One configured lead source.

    `name` must be unique across sources.yaml; `kind` is the collector type.
    Subclasses implement `collect()` and yield RawItem objects. They must
    only talk to documented public APIs or explicitly permitted endpoints
    (see docs/05-lead-source-compliance.md).
    """

    kind: str = ""

    def __init__(self, name: str, options: dict[str, Any], settings: Settings):
        self.name = name
        self.options = options or {}
        self.settings = settings
        # TimeWindow of the current run (set by run_collection); collectors use it to
        # skip obviously old results early. The binding check is pipeline.recency.
        self.window = None
        # Keywords chosen in the dashboard for this run (validated, see collectors.keywords).
        # Empty = the source's built-in queries from sources.yaml.
        self.keywords: list[str] = []

    def search_queries(self, default: Optional[list[str]] = None) -> list[tuple[Optional[str], str]]:
        """[(keyword or None, query)]: the run's keywords in this platform's query format,
        or the built-in queries (keyword None) when the run has no keywords."""
        from .keywords import keyword_queries

        if self.keywords:
            return keyword_queries(self.kind, self.options, self.keywords)
        return [(None, q) for q in (self.options.get("queries") or default or [])]

    def keyword_filter(self, text: str) -> Optional[list[str]]:
        """For sources that cannot search: None = keep the post (no keywords this run);
        [] = drop it (no keyword in it); [kw, ...] = keep it, these keywords matched."""
        from .keywords import matching_keywords

        if not self.keywords:
            return None
        return matching_keywords(text, self.keywords)

    def earliest(self):
        """Earliest acceptable publication time for this run (UTC)."""
        from ..pipeline.recency import TimeWindow

        w = self.window or TimeWindow.last_days(self.settings.recency_days)
        return w.bounds()[0]

    @abstractmethod
    def collect(self) -> Iterable[RawItem]:
        ...

    def http(self) -> httpx.Client:
        # retries=3 re-tries failed connections (DNS lookup failures, refused /
        # reset connections) before giving up; HTTP error codes are not retried.
        return httpx.Client(
            transport=httpx.HTTPTransport(retries=3),
            timeout=self.settings.http_timeout,
            headers={"User-Agent": self.settings.user_agent},
            follow_redirects=True,
        )


_TAG_RE = re.compile(r"<[^>]+>")
_P_RE = re.compile(r"</?p\s*/?>|<br\s*/?>", re.I)


def html_to_text(value: Optional[str]) -> str:
    if not value:
        return ""
    value = _P_RE.sub("\n", value)
    value = _TAG_RE.sub("", value)
    value = html.unescape(value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def from_unix(ts: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        from email.utils import parsedate_to_datetime

        try:
            dt = parsedate_to_datetime(str(value))
        except (TypeError, ValueError, IndexError):
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
