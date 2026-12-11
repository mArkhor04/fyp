"""Run one collection and/or scoring pass from the command line.

    python -m scripts.run_once                 # collect from all enabled sources, then score
    python -m scripts.run_once --only hn_whoishiring --no-score
    python -m scripts.run_once --score-only --rescore
"""

from __future__ import annotations

import argparse
import json

from app.config import get_settings
from app.db import get_db
from app.enrichment.agent import enrich_qualified
from app.pipeline.ingest import run_collection
from app.scoring.service import score_pending


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--only", nargs="*", help="source names from config/sources.yaml")
    p.add_argument("--no-score", action="store_true")
    p.add_argument("--score-only", action="store_true")
    p.add_argument("--rescore", action="store_true")
    p.add_argument("--enrich", action="store_true", help="run the Agent-Reach contact-enrichment agent")
    a = p.parse_args()
    s, db = get_settings(), get_db()
    if not a.score_only:
        rep = run_collection(db, s, a.only)
        print(json.dumps({k: v.__dict__ for k, v in rep.sources.items()}, indent=2, default=str))
        print("TOTALS", rep.totals())
    if not a.no_score:
        print("SCORING", score_pending(db, s, limit=1000, rescore=a.rescore))
    if a.enrich:
        print("ENRICH", enrich_qualified(db, s))


if __name__ == "__main__":
    main()
