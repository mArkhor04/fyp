"""Distribute one content item to several platforms, independently.

* Every platform is attempted on its own: a failure, missing config or a
  disabled platform never affects the others.
* Idempotent: a platform where the item is already published/submitted is
  skipped (pass force=True to override).
* PUBLISH_DRY_RUN=true (default) builds and records the exact payload but
  sends nothing. Manual (freelance) workflows are created in either mode
  because they send nothing anyway.
* Every attempt is stored in `publications` and logged, secrets redacted.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from bson import ObjectId

from ..config import Settings
from .base import ContentItem, PublishError, Publisher, PublishResult, PublishStatus, redact
from .facebook import FacebookPublisher
from .freelance import WORKFLOWS, ManualFreelancePublisher
from .google_indexing import GoogleIndexingPublisher
from .x_twitter import XPublisher

log = logging.getLogger("leadgen.publishing")

AUTOMATED = ("x", "facebook", "google")
ALL_PLATFORMS = AUTOMATED + tuple(WORKFLOWS)


def build_publishers(settings: Settings, http: httpx.Client | None = None) -> dict[str, Publisher]:
    pubs: dict[str, Publisher] = {
        "x": XPublisher(settings, http),
        "facebook": FacebookPublisher(settings, http),
        "google": GoogleIndexingPublisher(settings, http),
    }
    for p in WORKFLOWS:
        pubs[p] = ManualFreelancePublisher(p, settings, http)
    return pubs


def _record(db, content_id, res: PublishResult, payload: Optional[dict], dry_run: bool) -> dict:
    doc = {"content_id": content_id, **res.to_doc(), "payload": redact(payload), "dry_run": dry_run,
           "attempted_at": datetime.now(timezone.utc)}
    doc["_id"] = db.publications.insert_one(doc).inserted_id
    level = logging.WARNING if res.status == PublishStatus.FAILED else logging.INFO
    log.log(level, "publish content=%s platform=%s status=%s id=%s error=%s", content_id, res.platform,
            res.status, res.external_id, res.error)
    return doc


def distribute(db, settings: Settings, content_id, platforms: list[str],
               publishers: dict[str, Publisher] | None = None, force: bool = False,
               dry_run: Optional[bool] = None) -> list[dict]:
    oid = content_id if isinstance(content_id, ObjectId) else ObjectId(str(content_id))
    doc = db.content.find_one({"_id": oid})
    if doc is None:
        raise KeyError("content not found")
    item = ContentItem.from_doc(doc)
    pubs = publishers or build_publishers(settings)
    dry = settings.publish_dry_run if dry_run is None else dry_run
    out = []
    for platform in dict.fromkeys(platforms):  # de-duplicate, keep order
        pub = pubs.get(platform)
        if pub is None:
            out.append(_record(db, oid, PublishResult(platform, PublishStatus.SKIPPED,
                                                      error=f"unknown platform '{platform}'"), None, dry))
            continue
        if not pub.enabled():
            out.append(_record(db, oid, PublishResult(platform, PublishStatus.SKIPPED,
                                                      error="not configured: " + ", ".join(pub.missing_config())),
                               None, dry))
            continue
        if not force:
            prev = db.publications.find_one({"content_id": oid, "platform": platform,
                                             "status": {"$in": sorted(PublishStatus.DONE)}, "dry_run": False})
            if prev:
                out.append(_record(db, oid, PublishResult(platform, PublishStatus.SKIPPED,
                                                          external_id=prev.get("external_id"),
                                                          external_url=prev.get("external_url"),
                                                          error="already published (use force to repeat)"),
                                   None, dry))
                continue
        payload = None
        try:
            payload = pub.prepare(item)
            if dry and pub.automated:
                res = PublishResult(platform, PublishStatus.DRY_RUN, detail={"note": "PUBLISH_DRY_RUN=true"})
            else:
                res = pub.send(item, payload)
        except PublishError as exc:
            res = PublishResult(platform, PublishStatus.FAILED, error=str(exc), retryable=exc.retryable,
                                detail=redact(exc.detail))
        except Exception as exc:  # a bug in one integration must not stop the others
            log.exception("publisher %s crashed", platform)
            res = PublishResult(platform, PublishStatus.FAILED, error=f"{type(exc).__name__}: {exc}")
        out.append(_record(db, oid, res, payload, dry and pub.automated))
    db.content.update_one({"_id": oid}, {"$set": {"last_distributed_at": datetime.now(timezone.utc)}})
    return out


def complete_manual(db, publication_id, external_url: str, note: str = "") -> bool:
    """A person finished a manual workflow: record where it was published."""
    oid = publication_id if isinstance(publication_id, ObjectId) else ObjectId(str(publication_id))
    res = db.publications.update_one(
        {"_id": oid, "status": PublishStatus.MANUAL_REQUIRED},
        {"$set": {"status": PublishStatus.PUBLISHED, "external_url": external_url, "manual_note": note,
                  "dry_run": False, "completed_at": datetime.now(timezone.utc)}})
    return res.modified_count == 1
