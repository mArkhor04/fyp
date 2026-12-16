"""Recency: parsing, time zones, provenance and the gate at every stage."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.models import RawItem
from app.pipeline.dedup import NearDupIndex
from app.pipeline.ingest import SourceStats, process_items
from app.pipeline.recency import (RecencyReason, check_recency, parse_publication_date,
                                  to_utc)

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
BODY = ("We need a contractor to build a Flutter mobile app and a Node.js API for our clinic booking system. "
        "Remote is fine, budget about $10k. Email jobs@clinic.test to apply.")


# --- parsing ------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("2026-12-10T08:00:00Z", datetime(2026, 12, 10, 8, tzinfo=UTC)),
    ("2026-12-10T08:00:00+05:00", datetime(2026, 12, 10, 3, tzinfo=UTC)),       # PKT -> UTC
    ("2026-12-10T08:00:00-08:00", datetime(2026, 12, 10, 16, tzinfo=UTC)),      # PST -> UTC
    ("Thu, 10 Dec 2026 08:00:00 GMT", datetime(2026, 12, 10, 8, tzinfo=UTC)),   # RFC 2822
    (1797120000, datetime(2026, 12, 13, tzinfo=UTC)),                             # unix seconds
    (1797120000000, datetime(2026, 12, 13, tzinfo=UTC)),                          # unix milliseconds
    ("1797120000", datetime(2026, 12, 13, tzinfo=UTC)),
])
def test_parse_absolute_formats_to_utc(value, expected):
    assert parse_publication_date(value, NOW) == expected


def test_naive_and_date_only_values_take_the_earliest_possible_instant():
    # naive 2026-12-10 08:00 could be anywhere from UTC+14 to UTC-12: assume UTC+14 (oldest)
    assert parse_publication_date("2026-12-10T08:00:00", NOW) == datetime(2026, 12, 9, 18, tzinfo=UTC)
    assert parse_publication_date("2026-12-10", NOW) == datetime(2026, 12, 9, 10, tzinfo=UTC)
    assert parse_publication_date(date(2026, 12, 10), NOW) == datetime(2026, 12, 9, 10, tzinfo=UTC)


@pytest.mark.parametrize("phrase,age", [
    ("2 hours ago", timedelta(hours=3)),
    ("an hour ago", timedelta(hours=2)),
    ("3 days ago", timedelta(days=4)),         # "3 days ago" spans [3d, 4d): take 4d
    ("1 week ago", timedelta(weeks=2)),
    ("Posted 5 minutes ago", timedelta(minutes=6)),
    ("7d ago", timedelta(days=8)),
    ("just now", timedelta(minutes=1)),
])
def test_relative_timestamps_resolve_against_retrieval_time(phrase, age):
    assert parse_publication_date(phrase, NOW) == NOW - age


def test_yesterday_and_today_are_calendar_days_not_24h():
    # "Yesterday" retrieved at 2026-12-11 12:00 UTC: anything on Dec 10 -> earliest is Dec 10 00:00 UTC+14
    assert parse_publication_date("Yesterday", NOW) == datetime(2026, 12, 9, 10, tzinfo=UTC)
    assert parse_publication_date("today", NOW) == datetime(2026, 12, 10, 10, tzinfo=UTC)


def test_relative_time_uses_retrieval_time_not_processing_time():
    fetched = NOW - timedelta(days=5)
    assert parse_publication_date("2 days ago", fetched) == NOW - timedelta(days=8)


@pytest.mark.parametrize("value", [None, "", "soon", "last update: recently", "03/04/2026", "2026-13-45",
                                   "31/02/2026", True, -5, "not a date"])
def test_unparsable_or_ambiguous_dates_are_none(value):
    assert parse_publication_date(value, NOW) is None


def test_unambiguous_day_first_date_is_accepted():
    assert parse_publication_date("25/11/2026", NOW).date() == date(2026, 11, 24)  # earliest (UTC+14)


# --- the gate -------------------------------------------------------------------------

def test_7_day_window_accepts_6_days_rejects_8_days():
    assert check_recency(NOW - timedelta(days=6), 7, NOW).valid
    r = check_recency(NOW - timedelta(days=8), 7, NOW)
    assert not r.valid and r.reason == RecencyReason.STALE


def test_boundary_uses_exact_instant():
    assert check_recency(NOW - timedelta(days=7) + timedelta(seconds=1), 7, NOW).valid
    assert not check_recency(NOW - timedelta(days=7, seconds=1), 7, NOW).valid


def test_timezone_difference_near_the_boundary():
    # 6d23h old in UTC, written as a +05:00 wall time: same instant, still valid
    pub = (NOW - timedelta(days=6, hours=23)).astimezone(timezone(timedelta(hours=5)))
    assert check_recency(pub, 7, NOW).valid
    # a naive wall time near the boundary is treated as the oldest reading -> rejected
    naive = (NOW - timedelta(days=6, hours=23)).replace(tzinfo=None)
    assert not check_recency(to_utc(naive), 7, NOW).valid


def test_missing_future_and_untrusted_dates_are_rejected():
    assert check_recency(None, 7, NOW).reason == RecencyReason.MISSING
    assert check_recency(NOW + timedelta(days=2), 7, NOW).reason == RecencyReason.FUTURE
    assert check_recency(NOW + timedelta(minutes=5), 7, NOW).valid  # small clock skew tolerated
    for src in ("search_index", "updated", "retrieved", "unknown"):
        assert check_recency(NOW - timedelta(days=1), 7, NOW, src).reason == RecencyReason.UNTRUSTED


# --- ingest -----------------------------------------------------------------------------

def item(sid, days, src="platform_created", posted=None):
    return RawItem(source="s", source_id=sid, url=f"https://x.test/{sid}", title=f"Clinic app {sid}",
                   text=f"{BODY} ref {sid} " + "x" * int(sid),
                   posted_at=posted if posted is not None else (NOW - timedelta(days=days) if days is not None else None),
                   date_source=src)


def test_ingest_8_day_old_post_rejected_even_if_recently_indexed(db, settings):
    settings.recency_days = 7
    items = [
        item("1", 6),                           # fresh: stored
        item("2", 8),                           # 8 days old: stale
        item("3", 1, src="search_index"),       # "recent" date came from a search index only
        item("4", None),                        # no date
        item("5", None, posted=NOW + timedelta(days=3)),  # future-dated
        item("6", 1, src=None),                 # collector gave no provenance
    ]
    st = SourceStats()
    process_items(db, settings, items, st, NearDupIndex(), now=NOW)
    assert (st.inserted, st.stale, st.undated, st.future_dated) == (1, 1, 3, 1)
    reasons = {d["source_id"]: d.get("rejected_reason") for d in db.raw_items.find()}
    assert reasons == {"1": None, "2": "outside_recency_window", "3": "untrusted_date_source",
                       "4": "missing_publication_date", "5": "publication_date_in_future",
                       "6": "untrusted_date_source"}
    lead = db.leads.find_one()
    assert lead["posted_at"] == NOW - timedelta(days=6) and lead["date_source"] == "platform_created"


def test_ingest_logs_rejections(db, settings, caplog):
    import logging
    settings.recency_days = 7
    with caplog.at_level(logging.INFO, logger="leadgen.rejections"):
        process_items(db, settings, [item("2", 8)], SourceStats(), NearDupIndex(), now=NOW)
    assert "reason=outside_recency_window" in caplog.text


# --- scoring / display / export ------------------------------------------------------------

def _store(db, settings, days, sid="1", now=None):
    reference = now or NOW
    process_items(db, settings, [item(sid, days, posted=reference - timedelta(days=days))],
                  SourceStats(), NearDupIndex(), now=reference)


def test_lead_that_ages_out_is_expired_and_never_sent_to_llm(db, settings):
    from app.scoring.service import score_pending

    settings.recency_days = 7
    _store(db, settings, 6)                                  # fresh when collected

    class NoLLM:
        def available(self):
            return True

        backend = "llm:test"

        def batches(self, leads):
            return [leads] if leads else []

        def classify_batch(self, leads):
            raise AssertionError("expired lead must not reach the LLM")

    settings.scoring_backend = "llm"
    res = score_pending(db, settings, llm=NoLLM(), now=NOW + timedelta(days=3))  # now 9 days old
    lead = db.leads.find_one()
    assert res["expired"] == 1 and lead["status"] == "expired"
    a = lead["score"]["assessment"]
    assert a["recency_valid"] is False and a["decision"] == "rejected" and a["relevance_score"] == 0


def test_llm_cannot_override_recency(db, settings):
    """Even if the model claims the post is fresh and perfect, the code decides."""
    from app.pipeline.recency import check_recency as cr
    from app.scoring.assessment import finalize

    lead = {"title": "x", "text": "We need a developer to build our booking website."}
    raw = {"intent": "looking_to_hire", "lead_type": "project_request", "is_technical_request": True,
           "technical_category": "Web Development", "confidence": 1.0, "recency_valid": True,
           "publication_date": NOW.isoformat(), "decision": "qualified",
           "hiring_evidence": "We need a developer to build our booking website.",
           "criteria": {"hiring_intent": 30, "service_relevance": 25, "project_specificity": 15,
                        "business_need": 15, "conversion_likelihood": 15}}
    a = finalize(raw, lead, cr(NOW - timedelta(days=8), 7, NOW), scorer="t", qualify_threshold=0.6,
                 uncertain_threshold=0.4, min_confidence=0.6)
    assert a.decision == "rejected" and a.relevance_score == 0 and a.recency_valid is False


def test_display_and_export_reapply_the_window(db, settings):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.db import get_db
    from app.main import app
    from app.scoring.service import score_pending

    real_now = datetime.now(UTC)
    _store(db, settings, 2, "1", now=real_now)
    _store(db, settings, 29, "22", now=real_now)
    score_pending(db, settings)
    # simulate time passing for the second lead: publication now outside the window
    db.leads.update_one({"source_id": "22"}, {"$set": {"posted_at": real_now - timedelta(days=31)}})
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as c:
            ids = {i["source_id"] for i in c.get("/api/leads").json()["items"]}
            assert ids == {"1"}
            assert c.get("/api/leads", params={"include_expired": True}).json()["total"] == 2
            exported = c.get("/api/leads/export/all", params={"fmt": "json", "decision": "any"}).json()
            assert [r["id"] for r in exported] == [str(db.leads.find_one({"source_id": "1"})["_id"])]
    finally:
        app.dependency_overrides.clear()
