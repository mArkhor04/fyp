"""Extract *published* contact channels (emails, websites) from lead text.

Only contact details the poster published in the post itself are extracted.
We never guess or brute-force email addresses (see data-handling policy).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Common obfuscations: "jobs [at] acme [dot] com", "jobs at acme dot com", "jobs(at)acme.com"
OBFUSCATED_RE = re.compile(
    r"\b([A-Za-z0-9._%+-]+)\s*(?:\[at\]|\(at\)|\{at\}|\sat\s)\s*"
    r"([A-Za-z0-9-]+(?:\s*(?:\[dot\]|\(dot\)|\{dot\}|\sdot\s|\.)\s*[A-Za-z0-9-]+)+)\b",
    re.I,
)
DOT_RE = re.compile(r"\s*(?:\[dot\]|\(dot\)|\{dot\}|\sdot\s)\s*", re.I)
URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.I)

IGNORE_EMAIL_DOMAINS = {"example.com", "example.org", "email.com", "domain.com"}
IGNORE_SITE_HOSTS = {
    "news.ycombinator.com", "reddit.com", "www.reddit.com", "redd.it", "imgur.com", "i.imgur.com",
    "github.com", "gist.github.com", "twitter.com", "x.com", "linkedin.com", "www.linkedin.com",
    "youtube.com", "www.youtube.com", "youtu.be", "docs.google.com", "forms.gle", "calendly.com",
}
_TLD_RE = re.compile(r"\.[a-z]{2,}$")


def extract_emails(text: str) -> list[str]:
    found = {m.group(0).lower().rstrip(".") for m in EMAIL_RE.finditer(text or "")}
    for m in OBFUSCATED_RE.finditer(text or ""):
        user, domain = m.group(1), DOT_RE.sub(".", m.group(2)).replace(" ", "")
        if _TLD_RE.search(domain.lower()):
            found.add(f"{user}@{domain}".lower())
    return sorted(e for e in found if e.split("@", 1)[1] not in IGNORE_EMAIL_DOMAINS)


def extract_websites(text: str) -> list[str]:
    sites: set[str] = set()
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(".,;:!?)]")
        host = urlsplit(url).netloc.lower()
        if not host or host in IGNORE_SITE_HOSTS or host.removeprefix("www.") in IGNORE_SITE_HOSTS:
            continue
        sites.add(f"https://{host.removeprefix('www.')}")
    return sorted(sites)


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower()
