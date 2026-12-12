"""Publication-date parsing and the recency window, the same for every source.

Rules (enforced in code, never delegated to the LLM)
----------------------------------------------------
1. Only the ORIGINAL PUBLICATION time counts. Edited/updated/indexed/crawled
   timestamps are never accepted as a substitute. Every RawItem says where its
   date came from (`date_source`); only TRUSTED_DATE_SOURCES pass.
2. Everything is compared in UTC. Aware datetimes are converted to UTC.
3. Imprecise values are interpreted CONSERVATIVELY - as the *earliest* instant
   they could denote - so imprecision can only make a post look older, never
   newer:
     * naive timestamp (no zone)  -> assume the earliest zone, UTC+14
     * date only "2026-12-05"     -> 00:00 at UTC+14 on that date
     * "3 days ago"               -> reference - 4 days (anything in [3d, 4d) is "3 days ago")
     * "yesterday"                -> start of the day before the reference day, UTC+14
4. Relative phrases are resolved against the time the item was RETRIEVED
   (`reference`), not against the time the pipeline happens to process it.
5. Missing, unparsable, ambiguous (e.g. 03/04/2026) or future dates are
   rejected - never assumed recent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

UTC = timezone.utc
EARLIEST_TZ = timezone(timedelta(hours=14))  # the zone whose wall clock is furthest ahead
FUTURE_TOLERANCE = timedelta(minutes=10)      # clock skew between us and the source

# Where a date came from. Only these are accepted as publication dates.
TRUSTED_DATE_SOURCES = {
    "platform_created",   # creation time from the platform API (HN created_at_i, reddit created_utc, GitHub created_at)
    "feed_published",     # RSS/Atom <published>/<pubDate> (never <updated>)
    "page_published",     # page's own publication metadata, read from the page itself (Jina Reader)
    "platform_id",        # decoded from the platform's own post id (X/Twitter snowflake ids embed creation ms)
}
UNTRUSTED_DATE_SOURCES = {
    "search_index",       # date reported by a search engine index (may be crawl/index date)
    "updated",            # last-modified / updated time
    "retrieved",          # our own fetch time
}


class RecencyReason:
    OK = "ok"
    MISSING = "missing_publication_date"
    INVALID = "invalid_publication_date"
    UNTRUSTED = "untrusted_date_source"
    FUTURE = "publication_date_in_future"
    STALE = "outside_recency_window"
    AFTER_END = "after_custom_window_end"


@dataclass(frozen=True)
class RecencyResult:
    valid: bool
    reason: str
    published_at: Optional[datetime]
    cutoff: datetime
    age_days: Optional[float] = None

    def as_dict(self) -> dict:
        return {"recency_valid": self.valid, "recency_reason": self.reason,
                "publication_date": self.published_at.isoformat() if self.published_at else None,
                "recency_cutoff": self.cutoff.isoformat(),
                "age_days": round(self.age_days, 2) if self.age_days is not None else None}


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_utc(dt: datetime) -> datetime:
    """Aware -> UTC. Naive -> earliest possible instant (assume UTC+14)."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        dt = dt.replace(tzinfo=EARLIEST_TZ)
    return dt.astimezone(UTC)


def stored_utc(dt: Any) -> Optional[datetime]:
    """A datetime read back from MongoDB. We only ever store UTC, so naive means UTC."""
    if not isinstance(dt, datetime):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


_UNITS = {
    "second": timedelta(seconds=1), "sec": timedelta(seconds=1), "s": timedelta(seconds=1),
    "minute": timedelta(minutes=1), "min": timedelta(minutes=1), "m": timedelta(minutes=1),
    "hour": timedelta(hours=1), "hr": timedelta(hours=1), "h": timedelta(hours=1),
    "day": timedelta(days=1), "d": timedelta(days=1),
    "week": timedelta(weeks=1), "wk": timedelta(weeks=1), "w": timedelta(weeks=1),
    "month": timedelta(days=31), "mo": timedelta(days=31),
    "year": timedelta(days=366), "yr": timedelta(days=366), "y": timedelta(days=366),
}
_REL_RE = re.compile(
    r"^(?:about |around |over |almost )?(?P<n>\d+|an?|one)\s*"
    r"(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|wks?|months?|mos?|years?|yrs?|[smhdwy])"
    r"\s+ago$", re.I)
_SLASH_RE = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$")


def _start_of_day_earliest(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=EARLIEST_TZ).astimezone(UTC)


def parse_relative(text: str, reference: datetime) -> Optional[datetime]:
    t = re.sub(r"\s+", " ", text.strip().lower()).removeprefix("posted ").strip()
    ref = to_utc(reference)
    if t in ("just now", "now", "moments ago", "a moment ago", "few seconds ago"):
        return ref - timedelta(minutes=1)
    if t == "today":
        return _start_of_day_earliest(ref.date())
    if t == "yesterday":
        return _start_of_day_earliest(ref.date() - timedelta(days=1))
    if t in ("last week", "a week ago"):
        return ref - timedelta(weeks=2)
    m = _REL_RE.match(t)
    if not m:
        return None
    n_raw, unit = m.group("n"), m.group("unit").lower()
    n = 1 if n_raw in ("a", "an", "one") else int(n_raw)
    key = unit if unit in _UNITS else unit.rstrip("s")
    step = _UNITS.get(key)
    if step is None:
        return None
    # "N units ago" covers [N, N+1) units: take the oldest end.
    return ref - step * (n + 1)


def parse_publication_date(value: Any, reference: Optional[datetime] = None) -> Optional[datetime]:
    """Parse any timestamp a source may give into a UTC datetime, or None.

    Accepts datetime, date, unix epoch (seconds or milliseconds), ISO-8601,
    RFC 2822 and relative English phrases ("2 hours ago", "yesterday").
    """
    if value is None or value == "":
        return None
    reference = reference or utc_now()
    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, date):
        return _start_of_day_earliest(value)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:  # milliseconds
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=UTC) if ts > 0 else None
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{9,13}(\.\d+)?", s):
        return parse_publication_date(float(s), reference)
    rel = parse_relative(s, reference)
    if rel is not None:
        return rel
    m = _SLASH_RE.match(s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a <= 12 and b <= 12 and a != b:
            return None  # 03/04/2026: March 4 or 3 April? unverifiable -> reject
        day, month = (a, b) if a > 12 else (b, a)
        try:
            return _start_of_day_earliest(date(y, month, day))
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return _start_of_day_earliest(date.fromisoformat(s))
        except ValueError:
            return None
    try:
        return to_utc(datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00")))
    except ValueError:
        pass
    try:
        return to_utc(parsedate_to_datetime(s))
    except (TypeError, ValueError, IndexError):
        return None


MAX_WINDOW = timedelta(days=366)
# Presets offered to the dashboard (value = hours). The backend accepts any value in range.
WINDOW_PRESETS = {"1h": 1, "6h": 6, "12h": 12, "24h": 24, "3d": 72, "7d": 168, "14d": 336, "30d": 720}


class WindowError(ValueError):
    """An invalid time window was requested (bad range, too large, in the future...)."""


@dataclass(frozen=True)
class TimeWindow:
    """Which publication times are acceptable.

    relative:  `max_age` - "published within the last N hours", always measured from *now*
               (so a lead collected for "last 24h" drops out of view 24h after publication);
    absolute:  `start` .. `end` (UTC) - a custom range; `end` may be omitted (= now).
    """

    max_age: Optional[timedelta] = None
    start: Optional[datetime] = None
    end: Optional[datetime] = None

    # -- constructors / validation ---------------------------------------
    @classmethod
    def last_hours(cls, hours: float) -> "TimeWindow":
        try:
            h = float(hours)
        except (TypeError, ValueError):
            raise WindowError("hours must be a number") from None
        if not (0 < h <= MAX_WINDOW.total_seconds() / 3600):
            raise WindowError(f"hours must be between 0 and {int(MAX_WINDOW.total_seconds() // 3600)}")
        return cls(max_age=timedelta(hours=h))

    @classmethod
    def last_days(cls, days: float) -> "TimeWindow":
        return cls.last_hours(float(days) * 24)

    @classmethod
    def between(cls, start: Any, end: Any = None, now: Optional[datetime] = None) -> "TimeWindow":
        now = to_utc(now or utc_now())
        s = parse_publication_date(start, now) if not isinstance(start, datetime) else to_utc(start)
        e = (parse_publication_date(end, now) if not isinstance(end, datetime) else to_utc(end)) if end else None
        if s is None:
            raise WindowError("custom range needs a valid start (ISO-8601, include a time zone)")
        if end and e is None:
            raise WindowError("custom range end is not a valid date")
        if e is not None and e <= s:
            raise WindowError("custom range end must be after its start")
        if s > now:
            raise WindowError("custom range start is in the future")
        if (e or now) - s > MAX_WINDOW:
            raise WindowError("custom range may span at most 366 days")
        return cls(start=s, end=e)

    @classmethod
    def from_request(cls, preset: Optional[str] = None, hours: Optional[float] = None,
                     start: Any = None, end: Any = None, default_days: float = 30,
                     now: Optional[datetime] = None) -> "TimeWindow":
        """Build from API parameters; precedence: custom start/end > hours > preset > default."""
        if start:
            return cls.between(start, end, now)
        if end:
            raise WindowError("custom range needs a start")
        if hours is not None:
            return cls.last_hours(hours)
        if preset:
            if preset not in WINDOW_PRESETS:
                raise WindowError(f"unknown preset '{preset}' (use one of {', '.join(WINDOW_PRESETS)})")
            return cls.last_hours(WINDOW_PRESETS[preset])
        return cls.last_days(default_days)

    @classmethod
    def from_dict(cls, d: Optional[dict], default_days: float = 30) -> "TimeWindow":
        if not d:
            return cls.last_days(default_days)
        if d.get("max_age_hours") is not None:
            return cls.last_hours(d["max_age_hours"])
        return cls(start=stored_utc(d.get("start")) or to_utc(parse_publication_date(d.get("start"))),
                   end=(stored_utc(d.get("end")) or parse_publication_date(d.get("end"))) if d.get("end") else None)

    # -- use ----------------------------------------------------------------
    def bounds(self, now: Optional[datetime] = None) -> tuple[datetime, datetime]:
        """(earliest accepted publication, latest accepted publication) in UTC."""
        now = to_utc(now or utc_now())
        if self.max_age is not None:
            return now - self.max_age, now + FUTURE_TOLERANCE
        return self.start, min(self.end, now + FUTURE_TOLERANCE) if self.end else now + FUTURE_TOLERANCE

    def to_dict(self) -> dict:
        if self.max_age is not None:
            return {"max_age_hours": round(self.max_age.total_seconds() / 3600, 4)}
        return {"start": self.start, "end": self.end}

    def describe(self) -> str:
        if self.max_age is not None:
            h = self.max_age.total_seconds() / 3600
            if h >= 48 and h % 24 == 0:
                return f"last {h / 24:g} days"
            return "last hour" if h == 1 else f"last {h:g} hours"
        return f"{self.start.isoformat()} .. {self.end.isoformat() if self.end else 'now'}"

    def mongo_filter(self, now: Optional[datetime] = None) -> dict:
        lo, hi = self.bounds(now)
        return {"posted_at": {"$gte": lo, "$lte": hi}}


def as_window(window_or_days: Any) -> TimeWindow:
    if isinstance(window_or_days, TimeWindow):
        return window_or_days
    return TimeWindow.last_days(float(window_or_days))


def cutoff_for(recency_days: float, now: Optional[datetime] = None) -> datetime:
    return to_utc(now or utc_now()) - timedelta(days=float(recency_days))


def check_recency(published_at: Optional[datetime], window: Any, now: Optional[datetime] = None,
                  date_source: Optional[str] = "platform_created") -> RecencyResult:
    """The single deterministic recency gate used at ingest, scoring, display and export.

    `window` is a TimeWindow or a number of days (relative window)."""
    now = to_utc(now or utc_now())
    w = as_window(window)
    lo, hi = w.bounds(now)
    if published_at is None:
        return RecencyResult(False, RecencyReason.MISSING, None, lo)
    if not isinstance(published_at, datetime):
        return RecencyResult(False, RecencyReason.INVALID, None, lo)
    if date_source is not None and date_source not in TRUSTED_DATE_SOURCES:
        return RecencyResult(False, RecencyReason.UNTRUSTED, stored_utc(published_at), lo)
    pub = stored_utc(published_at)
    age = (now - pub).total_seconds() / 86400
    if pub > now + FUTURE_TOLERANCE:
        return RecencyResult(False, RecencyReason.FUTURE, pub, lo, age)
    if pub < lo:
        return RecencyResult(False, RecencyReason.STALE, pub, lo, age)
    if pub > hi:
        return RecencyResult(False, RecencyReason.AFTER_END, pub, lo, age)
    return RecencyResult(True, RecencyReason.OK, pub, lo, max(age, 0.0))


def recency_query(recency_days: float, now: Optional[datetime] = None) -> dict:
    """MongoDB filter matching leads that are still inside the window."""
    return {"posted_at": {"$gte": cutoff_for(recency_days, now)}}
