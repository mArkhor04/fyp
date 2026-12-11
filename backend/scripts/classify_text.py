"""Classify post texts with the configured scorer - a quick way to check Groq live.

    python -m scripts.classify_text "Need a Python developer to automate our invoicing"
    python -m scripts.classify_text --examples            # built-in client vs job-seeker set
    python -m scripts.classify_text --heuristic --examples

Treats every text as published now (recency is tested separately).
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone

from app.config import get_settings
from app.pipeline.recency import check_recency
from app.scoring import heuristic
from app.scoring.llm import GroqScorer

EXAMPLES = [
    ("client", "I'm looking for someone to build an e-commerce website."),
    ("client", "Need a Python developer to automate our business processes."),
    ("client", "Looking for an experienced ML engineer to develop a recommendation system."),
    ("client", "We need someone to create a Power BI dashboard for our company."),
    ("client", "Hiring a freelancer to develop an AI-powered application."),
    ("client", "Looking for a developer to build an MVP for my startup."),
    ("not", "I'm a Python developer looking for freelance projects."),
    ("not", "I have 3 years of experience in machine learning and am available for work."),
    ("not", "Looking for a remote data science job."),
    ("not", "I'm an expert in React and Node.js. DM me for projects."),
    ("not", "Available for hire as a freelance developer."),
    ("not", "Just shipped my side project, a Flask app that tracks my runs. Code on GitHub!"),
    ("not", "What is the best course to learn Power BI from scratch?"),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("texts", nargs="*")
    ap.add_argument("--examples", action="store_true")
    ap.add_argument("--heuristic", action="store_true", help="use the heuristic instead of Groq")
    ap.add_argument("--json", action="store_true", help="print the full assessment")
    a = ap.parse_args()
    s = get_settings()
    items = [("?", t) for t in a.texts] + (EXAMPLES if a.examples else [])
    if not items:
        ap.error("give texts or --examples")
    scorer = None if a.heuristic else GroqScorer(s)
    if scorer and not scorer.available():
        raise SystemExit("GROQ_API_KEY is not set (see backend/.env.example) - or pass --heuristic")
    now = datetime.now(timezone.utc)
    correct = 0
    for expected, text in items:
        lead = {"title": "", "text": text, "posted_at": now, "source": "cli"}
        rec = check_recency(now, s.recency_days, now)
        sc = scorer.score(lead, rec) if scorer else heuristic.score(lead, rec, s)
        d = sc.assessment
        ok = "" if expected == "?" else ("OK " if (d["decision"] == "qualified") == (expected == "client") else "XX ")
        correct += ok == "OK "
        print(f"{ok}{d['decision']:9} {d['relevance_score']:3}  {d['intent']:18} {text[:70]}")
        if a.json:
            print(json.dumps(d, indent=2, default=str))
    if a.examples:
        print(f"\n{correct}/{sum(1 for e, _ in items if e != '?')} examples classified as expected ({sc.backend})")


if __name__ == "__main__":
    main()
