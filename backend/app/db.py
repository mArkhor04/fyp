"""MongoDB access and index setup.

Collections
-----------
leads          one document per unique lead (see app.models.Lead)
raw_items      every item a collector returned, kept for audit (TTL 30 days)
runs           one document per collection / scoring run
suppression    opted-out or deletion-requested contacts (never contacted again)
labels_audit   history of manual verification decisions
deleted_leads  tombstones of leads the user deleted (ids + content hash only) so they are not re-collected
llm_cache      Groq classifications keyed by sha256(analysis config + post text)
gemini_cache   Gemini buyer-filter classifications keyed by sha256(prompt version + model + post text)
keyword_history collection keywords the user ran with (use count, last use)
llm_usage      one document per Groq / Gemini API call: tokens, latency, status (no prompt text)
content        content items to distribute (title, body, url, per-platform copy)
publications   every publish attempt / manual task, per platform
"""

from __future__ import annotations

from functools import lru_cache

from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database

from .config import get_settings


@lru_cache
def get_db() -> Database:
    s = get_settings()
    if s.use_mongomock:
        import mongomock

        client = mongomock.MongoClient()
    else:
        from pymongo import MongoClient

        client = MongoClient(s.mongo_uri, tz_aware=True, serverSelectionTimeoutMS=5000)
    db = client[s.mongo_db]
    ensure_indexes(db)
    return db


def ensure_indexes(db: Database) -> None:
    leads = db.leads
    leads.create_index([("fingerprint", ASCENDING)], unique=True, name="uniq_fingerprint")
    leads.create_index([("canonical_url", ASCENDING)], name="canonical_url")
    leads.create_index([("source", ASCENDING), ("source_id", ASCENDING)], unique=True, name="uniq_source_item")
    leads.create_index([("posted_at", DESCENDING)], name="posted_at")
    leads.create_index([("status", ASCENDING), ("score.value", DESCENDING)], name="status_score")
    leads.create_index([("label.value", ASCENDING)], name="label")
    db.raw_items.create_index([("fetched_at", ASCENDING)], expireAfterSeconds=30 * 24 * 3600, name="ttl_raw")
    db.suppression.create_index([("key", ASCENDING)], unique=True, name="uniq_key")
    db.runs.create_index([("started_at", DESCENDING)], name="started_at")
    db.deleted_leads.create_index([("source_id_key", ASCENDING)], unique=True, name="uniq_deleted_key")
    db.deleted_leads.create_index([("fingerprint", ASCENDING)], name="deleted_fingerprint")
    db.llm_cache.create_index([("key", ASCENDING)], unique=True, name="uniq_cache_key")
    db.gemini_cache.create_index([("key", ASCENDING)], unique=True, name="uniq_gemini_key")
    db.keyword_history.create_index([("key", ASCENDING)], unique=True, name="uniq_keyword")
    db.keyword_history.create_index([("last_used", DESCENDING)], name="keyword_last_used")
    db.llm_usage.create_index([("at", DESCENDING)], name="usage_at")
    db.content.create_index([("created_at", DESCENDING)], name="created_at")
    db.publications.create_index([("content_id", ASCENDING), ("platform", ASCENDING)], name="content_platform")
    db.publications.create_index([("attempted_at", DESCENDING)], name="attempted_at")
