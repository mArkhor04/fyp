"""Freelancing platforms: manual publishing workflow.

Why manual (checked Dec 2026 - re-check before changing):
  * Upwork - the official GraphQL API needs an approved key for a stated use
    case. It offers no way to publish profile or Project Catalog content, and
    Upwork warns that automation outside an approved scope can get accounts
    restricted or banned.
  * Fiverr - no public API for creating or editing gigs.
  * Freelancer.com - has an official API (approved apps, advanced OAuth
    scopes). Its bid and message endpoints would be automated outreach, which
    this project does not do; profile and portfolio publishing stays manual.

So the system writes copy that follows each platform's rules (no
off-platform contact details, field length limits), and stores a task with a
checklist. A person publishes it and records the URL with
POST /api/publications/{id}/complete. Nothing is sent to these sites.
"""

from __future__ import annotations

from .base import ContentItem, Publisher, PublishResult, PublishStatus

WORKFLOWS: dict[str, dict] = {
    "upwork": {
        "label": "Upwork",
        "home": "https://www.upwork.com",
        "where": "Profile overview, or Project Catalog -> Create a project",
        "steps": [
            "Sign in to Upwork with the agency/freelancer account",
            "Choose where the copy goes: Profile -> Overview, or Manage Project Catalog -> Create project",
            "Paste the title and text below; add portfolio items manually",
            "Do not add e-mail, phone or external links (not allowed before a contract)",
            "Submit; Project Catalog items are reviewed by Upwork before going live",
            "Record the public URL here with 'Mark done'",
        ],
    },
    "fiverr": {
        "label": "Fiverr",
        "home": "https://www.fiverr.com",
        "where": "Selling -> Gigs -> Create a new gig",
        "steps": [
            "Sign in to Fiverr as a seller",
            "Selling -> Gigs -> Create a new gig",
            "Use the 'I will ...' title, description and up to 5 tags below",
            "Set packages, pricing, delivery time and gallery images yourself",
            "Do not add contact details or external links (Fiverr rules)",
            "Publish, then record the gig URL here with 'Mark done'",
        ],
    },
    "freelancer": {
        "label": "Freelancer.com",
        "home": "https://www.freelancer.com",
        "where": "Profile -> Edit profile (headline/summary) or Portfolio -> Add item",
        "steps": [
            "Sign in to Freelancer.com",
            "Profile -> Edit profile: paste the headline and summary below, or add a Portfolio item",
            "Do not add contact details or external links",
            "Bid on projects by hand; automated bidding or messaging is not used by this system",
            "Record the profile/portfolio URL here with 'Mark done'",
        ],
    },
}


class ManualFreelancePublisher(Publisher):
    automated = False

    def __init__(self, platform: str, settings, http=None):
        super().__init__(settings, http)
        if platform not in WORKFLOWS:
            raise ValueError(f"unknown freelance platform {platform}")
        self.name = platform
        self.label = WORKFLOWS[platform]["label"] + " (manual)"

    def missing_config(self) -> list[str]:
        enabled = {p.strip().lower() for p in self.s.freelance_platforms.split(",") if p.strip()}
        return [] if self.name in enabled else [f"add '{self.name}' to FREELANCE_PLATFORMS"]

    def enabled(self) -> bool:
        return not self.missing_config()

    def prepare(self, item: ContentItem) -> dict:
        from ..content.generator import enforce_limits

        v = item.variants.get(self.name) or {"title": item.title, "text": item.body}
        copy = enforce_limits(self.name, v, None)
        wf = WORKFLOWS[self.name]
        return {"copy": copy, "where": wf["where"], "home": wf["home"], "steps": wf["steps"]}

    def send(self, item: ContentItem, prepared: dict) -> PublishResult:
        return PublishResult(self.name, PublishStatus.MANUAL_REQUIRED, detail={"task": prepared})
