"""Contact-enrichment agent (uses Agent-Reach as its web-reading tool).

For a qualified lead that has a company website but no published email, the
agent reads a small, fixed set of the company's own pages (home, /contact,
/about) through `agent-reach web read`, and records only email addresses the
company itself publishes there. It:
  * checks robots.txt before reading a page,
  * reads at most MAX_PAGES pages per lead,
  * never guesses address patterns (no "firstname@domain" generation),
  * skips leads whose email/domain is on the suppression list.
"""

from __future__ import annotations

import logging
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ..collectors.agent_reach import AgentReachClient
from ..collectors.base import CollectorError
from ..config import Settings
from ..models import LeadStatus
from ..pipeline import suppression
from ..pipeline.contacts import extract_emails

log = logging.getLogger(__name__)

CANDIDATE_PATHS = ["/contact", "/contact-us", "/about", "/"]
MAX_PAGES = 3


def robots_allows(url: str, user_agent: str, client: httpx.Client) -> bool:
    parts = urlsplit(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        r = client.get(robots_url, timeout=10)
    except httpx.HTTPError:
        return True  # unreachable robots.txt: RFC 9309 treats as allowed
    if r.status_code >= 400:
        return True
    rp = RobotFileParser()
    rp.parse(r.text.splitlines())
    return rp.can_fetch(user_agent, url)


def enrich_lead(db, lead: dict, settings: Settings, reach: AgentReachClient | None = None,
                http: httpx.Client | None = None) -> list[str]:
    sites = (lead.get("contact") or {}).get("websites") or []
    if not sites or (lead.get("contact") or {}).get("emails"):
        return []
    reach = reach or AgentReachClient(settings.agent_reach_bin, settings.agent_reach_timeout)
    http = http or httpx.Client(headers={"User-Agent": settings.user_agent}, follow_redirects=True)
    site = sites[0]
    host = urlsplit(site).netloc
    found: set[str] = set()
    pages = 0
    for path in CANDIDATE_PATHS:
        if pages >= MAX_PAGES or found:
            break
        url = urljoin(site, path)
        if not robots_allows(url, settings.user_agent, http):
            continue
        pages += 1
        try:
            items = reach.call("web", "read", url)
        except CollectorError as exc:
            log.info("enrich %s: %s", url, exc)
            continue
        for it in items:
            for e in extract_emails(it.get("text") or ""):
                if e.endswith("@" + host.removeprefix("www.")):  # only the company's own domain
                    found.add(e)
    emails = sorted(found)
    if emails and suppression.is_suppressed(db, emails):
        db.leads.update_one({"_id": lead["_id"]}, {"$set": {"status": LeadStatus.SUPPRESSED.value}})
        return []
    if emails:
        db.leads.update_one(
            {"_id": lead["_id"]},
            {"$set": {"contact.emails": emails,
                      "contact.channel_note": f"published on {host}",
                      "extra.enriched_by": "agent_reach:web.read"}},
        )
    return emails


def enrich_qualified(db, settings: Settings, limit: int = 20) -> dict:
    q = {"status": LeadStatus.QUALIFIED.value, "contact.emails": {"$size": 0},
         "contact.websites.0": {"$exists": True}, "extra.enrich_attempted": {"$ne": True}}
    stats = {"attempted": 0, "found": 0}
    for lead in db.leads.find(q).limit(limit):
        stats["attempted"] += 1
        if enrich_lead(db, lead, settings):
            stats["found"] += 1
        db.leads.update_one({"_id": lead["_id"]}, {"$set": {"extra.enrich_attempted": True}})
    return stats
