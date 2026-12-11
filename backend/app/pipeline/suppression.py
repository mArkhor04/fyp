"""Suppression list (opt-outs and deletion requests).

Only an SHA-256 hash of the lower-cased email / domain is stored,
so the list itself holds no readable personal data but can still block a
contact forever (data-handling policy section 5).
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from .contacts import email_domain


def key_for(value: str) -> str:
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()


def add(db, value: str, reason: str = "opt-out") -> str:
    k = key_for(value)
    db.suppression.update_one(
        {"key": k},
        {"$setOnInsert": {"key": k, "kind": "email" if "@" in value else "domain",
                          "reason": reason, "created_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return k


def is_suppressed(db, emails: list[str], websites: list[str] | None = None) -> bool:
    keys = set()
    for e in emails:
        keys.add(key_for(e))
        keys.add(key_for(email_domain(e)))
    for w in websites or []:
        keys.add(key_for(w.split("://", 1)[-1].split("/", 1)[0]))
    if not keys:
        return False
    return db.suppression.count_documents({"key": {"$in": list(keys)}}, limit=1) > 0


def purge_lead_data(db, value: str) -> int:
    """Deletion request: remove every lead containing this email/domain. Returns count."""
    v = value.strip().lower()
    if "@" in v:
        q = {"contact.emails": v}
    else:
        q = {"$or": [{"contact.emails": {"$regex": f"@{v.replace('.', r'[.]')}$"}},
                     {"contact.websites": f"https://{v}"}]}
    return db.leads.delete_many(q).deleted_count
