"""Synthetic demo data (clearly fictional) so the dashboard can be demoed offline.

Enabled with DEMO_SEED=true. The items deliberately include a cross-post, a
lightly edited repost, a stale post, an undated post and a job-seeker post so
the filters can be shown working. All companies, people and emails are invented
and use the reserved .test TLD (RFC 2606).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import Settings
from .models import RawItem
from .pipeline.dedup import NearDupIndex
from .pipeline.ingest import RunReport, SourceStats, process_items

NOW = datetime.now(timezone.utc)


def _d(days: float) -> datetime:
    return NOW - timedelta(days=days)


POSTS = [
    ("hn_whoishiring", "h1", "Brightleaf Health | Contract Flutter developer | REMOTE",
     "Brightleaf Health | Contract Flutter developer | REMOTE\nWe need a contractor to build the first version "
     "of our patient check-in app for iOS and Android with Flutter and a Node.js/Express REST API. 3-month "
     "project, budget around $15k. Email hiring@brightleaf.test with past work.", 2, {"thread_kind": "who_is_hiring"}),
    ("hn_whoishiring", "h2", "SEEKING FREELANCER - Northwind Bakery - Shopify store rebuild",
     "SEEKING FREELANCER - Northwind Bakery - Shopify store rebuild\nSmall bakery chain looking for a freelancer "
     "or small agency to rebuild our e-commerce store on Shopify and connect it to our POS. Remote is fine. "
     "Fixed price preferred. Contact: owner [at] northwind-bakery [dot] test", 4, {"thread_kind": "freelancer"}),
    ("hn_whoishiring", "h3", "Quantix | Senior Backend Engineer | San Francisco (ONSITE) | Full-time",
     "Quantix | Senior Backend Engineer | San Francisco (ONSITE) | Full-time\nFull-time role, salary + equity + "
     "benefits. Go and Kubernetes. In-office 5 days. Apply at https://quantix.test/careers", 3,
     {"thread_kind": "who_is_hiring"}),
    ("reddit_hiring", "r1", "[Hiring] Need a React + FastAPI dev to finish our MVP dashboard",
     "We are a 3-person startup and need someone to finish an MVP analytics dashboard (React frontend, Python "
     "FastAPI backend, Postgres). Roughly 6 weeks of work, remote, paid hourly ($35-50/hr depending on "
     "experience). DM or email founders@datapeak.test", 1, {"subreddit": "forhire"}),
    # cross-post of r1 in another subreddit (exact duplicate text)
    ("reddit_hiring", "r1b", "[Hiring] Need a React + FastAPI dev to finish our MVP dashboard",
     "We are a 3-person startup and need someone to finish an MVP analytics dashboard (React frontend, Python "
     "FastAPI backend, Postgres). Roughly 6 weeks of work, remote, paid hourly ($35-50/hr depending on "
     "experience). DM or email founders@datapeak.test", 1, {"subreddit": "hiring"}),
    ("reddit_hiring", "r2", "[Hiring] WordPress site for a dental clinic",
     "Looking for someone to build a simple WordPress website for our dental clinic: 6 pages, booking form, "
     "Google Maps, mobile friendly. Budget $800. Remote ok. https://smilecare.test", 6, {"subreddit": "forhire"}),
    # lightly edited repost of r2 a few days later
    ("reddit_hiring", "r2b", "[Hiring] WordPress site for a dental clinic (still looking)",
     "Still looking! Looking for someone to build a simple WordPress website for our dental clinic: 6 pages, booking "
     "form, Google Maps, mobile friendly. Budget $800. Remote ok. https://smilecare.test", 2,
     {"subreddit": "forhire"}),
    ("reddit_hiring", "r3", "[For Hire] Full stack developer, 5 years experience",
     "Hire me! I'm a full stack developer with React and Node.js experience. My portfolio: https://jdoe-dev.test",
     1, {"subreddit": "forhire"}),
    ("reddit_hiring", "r4", "[Hiring] AI chatbot for our customer support (LLM + website widget)",
     "E-commerce company looking for a contractor to build an LLM-powered support chatbot that answers order "
     "questions from our docs and plugs into our website. Remote, project-based, timeline 2 months. "
     "Email ops@kitecart.test", 3, {"subreddit": "jobbit"}),
    ("reddit_hiring", "r5", "[Hiring] Old post - need a PHP developer for Laravel bugs",
     "Need someone to fix a few Laravel bugs in our admin panel, remote, contract. Email it@oldco.test", 75,
     {"subreddit": "forhire"}),
    ("github_paid_issues", "g1", "Looking for a developer to add Stripe billing to our open-source SaaS (paid)",
     "We are looking for a developer to implement Stripe subscription billing in our Next.js + Node app. "
     "This is a paid contract task; bounty $1,200. Please comment with your experience.", 5,
     {"repo": "openlog/openlog-app", "labels": ["bounty", "help wanted"]}),
    ("github_paid_issues", "g2", "Bounty: Android app crashes on startup with Kotlin 2.0",
     "Paid bounty ($300) for fixing a startup crash in our Kotlin Android app after upgrading to Kotlin 2.0.", 9,
     {"repo": "tinytrack/tinytrack-android", "labels": ["bounty"]}),
    ("hn_whoishiring", "h4", "Fernway Logistics | Mobile + web dashboard for drivers | Remote | Contract",
     "Fernway Logistics | Mobile + web dashboard for drivers | Remote | Contract\nWe want an outsourced team to "
     "build a driver app (React Native) and a dispatcher web dashboard, deployed on AWS. Looking for an agency, "
     "not individuals. Timeline 4 months. Reach us at partners@fernway.test", 7, {"thread_kind": "who_is_hiring"}),
    ("hn_whoishiring", "h5", "Lumen Labs | ML Engineer | Berlin | Full-time",
     "Lumen Labs | ML Engineer | Berlin | Full-time\nPhD preferred, computer vision research, hybrid in Berlin. "
     "Salary and equity.", 8, {"thread_kind": "who_is_hiring"}),
]


def seed(db, settings: Settings) -> SourceStats:
    if db.leads.count_documents({}) > 0:
        return SourceStats()
    items = [RawItem(source=src, source_id=sid, url=f"https://demo.test/{src}/{sid}", title=title, text=text,
                     author=f"user_{sid[0]}{len(text) % 7}", posted_at=_d(age), date_source="platform_created",
                     extra={**extra, "synthetic": True})
             for src, sid, title, text, age, extra in POSTS]
    # Agent-Reach style results: one with a page-published date (stored), one undated (rejected)
    items.append(RawItem(source="ar_web_dev_partner", source_id="https://greenroot.test/rfp",
                         url="https://greenroot.test/rfp", title="Greenroot Co-op: RFP for member portal website",
                         text="Greenroot Co-op invites proposals from agencies for a member portal website with "
                              "login, events and payments. Fixed-price contract, remote vendors welcome. "
                              "Proposals due next month. Contact rfp@greenroot.test",
                         posted_at=_d(3), date_source="page_published", extra={"synthetic": True, "agent_reach_channel": "web",
                                                 "collected_via": "agent-reach web search + web read"}))
    items.append(RawItem(source="ar_web_dev_partner", source_id="https://oldsite.test/rfp",
                         url="https://oldsite.test/rfp", title="Website redesign RFP (no date on page)",
                         text="We invite proposals for a website redesign. Contact info@oldsite.test",
                         posted_at=None, extra={"synthetic": True, "agent_reach_channel": "web"}))
    report = RunReport(started_at=datetime.now(timezone.utc))
    stats = report.sources.setdefault("demo_seed", SourceStats())
    process_items(db, settings, items, stats, NearDupIndex())
    report.finished_at = datetime.now(timezone.utc)
    db.runs.insert_one(report.to_doc())
    return stats
