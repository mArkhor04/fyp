"""Duplicate / stale audit for Objective 1 (target: < 5 % duplicates, on >= 200 leads).

Two parts:
  1. Automatic check on a random sample: for every sampled lead, look for
     another stored lead that a *stricter-than-pipeline* test calls a duplicate
     (same canonical URL, or rapidfuzz token_set_ratio >= 90 on text), and count
     leads whose posted_at was already older than RECENCY_DAYS when collected.
  2. Writes audit_sample.csv so two team members can mark each row by hand
     (columns is_duplicate / is_stale / is_genuine_lead); the manual numbers are
     the ones reported, the automatic ones are a cross-check.

    python -m scripts.audit_leads --n 200 --out audit_sample.csv
"""

from __future__ import annotations

import argparse
import csv
import random
from datetime import timedelta

from rapidfuzz import fuzz

from app.config import get_settings
from app.db import get_db

TEXT_SIM = 90


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=200)
    p.add_argument("--out", default="audit_sample.csv")
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args()
    s, db = get_settings(), get_db()

    leads = list(db.leads.find({}, {"title": 1, "text": 1, "canonical_url": 1, "posted_at": 1,
                                    "collected_at": 1, "source": 1, "author": 1}))
    if not leads:
        print("no leads stored yet")
        return
    random.Random(a.seed).shuffle(leads)
    sample = leads[: a.n]

    dup_ids, stale_ids = set(), set()
    for x in sample:
        tx = f"{x.get('title', '')} {x.get('text', '')}"[:3000]
        for y in leads:
            if y["_id"] == x["_id"]:
                continue
            if x.get("canonical_url") and x.get("canonical_url") == y.get("canonical_url"):
                dup_ids.add(x["_id"])
                break
            ty = f"{y.get('title', '')} {y.get('text', '')}"[:3000]
            if abs(len(tx) - len(ty)) < 0.3 * max(len(tx), len(ty), 1) and fuzz.token_set_ratio(tx, ty) >= TEXT_SIM:
                dup_ids.add(x["_id"])
                break
        pa, ca = x.get("posted_at"), x.get("collected_at")
        if pa and ca and ca - pa > timedelta(days=s.recency_days):
            stale_ids.add(x["_id"])

    n = len(sample)
    print(f"sample size           : {n}  (target >= 200)")
    print(f"auto duplicate rate   : {len(dup_ids) / n:.2%}  (target < 5%)")
    print(f"auto stale rate       : {len(stale_ids) / n:.2%}")

    with open(a.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "source", "posted_at", "title", "url", "auto_dup", "auto_stale",
                    "is_duplicate", "is_stale", "is_genuine_lead", "rater"])
        for x in sample:
            w.writerow([x["_id"], x.get("source"), x.get("posted_at"), (x.get("title") or "")[:150],
                        x.get("canonical_url"), int(x["_id"] in dup_ids), int(x["_id"] in stale_ids),
                        "", "", "", ""])
    print(f"manual audit sheet    : {a.out}")


if __name__ == "__main__":
    main()
