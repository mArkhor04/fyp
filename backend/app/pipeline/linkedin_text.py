"""Normalise LinkedIn post text returned by search indexes (Exa via Agent-Reach or the Exa API).

The indexed text has this shape:

    # <post title> | <author> · LinkedIn · <date>

    **<author>**: <author's profile headline>

    ---

    <the post itself>

The profile headline is the author's tagline ("Helping businesses scale with AI",
"Open to fresher roles & internships"...), not the post. Left in, it makes a
genuine hiring post look like self-promotion and vice versa, and wastes tokens.
So the post body becomes the lead text and the headline is kept as metadata.
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlsplit

# "# <title> | <author> · LinkedIn · <date>" or "# <title> - <author> · <ISO date>"
_HEADER_RE = re.compile(r"^\s*#\s[^\n]*?·\s*(?:LinkedIn\s*·\s*[^\n]*|\d{4}-\d{2}-\d{2}T[^\n]*)\n+")
_HEADLINE_RE = re.compile(r"^\s*\*\*(?P<author>[^*\n]{1,120})\*\*\s*:\s*(?P<headline>[^\n]*)\n+", re.S)
_RULE_RE = re.compile(r"^\s*---\s*\n+")
_TRAILER_RE = re.compile(r"\n+\s*---\s*$")
# reaction / UI noise lines some extractions contain
_NOISE_LINE_RE = re.compile(r"^\s*(?:like|comment|repost|send|share|see more|follow|\d[\d,.]*\s*(?:reactions?|comments?|"
                            r"reposts?|followers?|likes?))\s*$", re.I | re.M)


def is_linkedin_url(url: Optional[str]) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def split_linkedin_text(text: str) -> tuple[str, Optional[str], Optional[str]]:
    """Return (post body, author headline, author name). Unknown shapes are returned unchanged."""
    t = text or ""
    author = headline = None
    m = _HEADER_RE.match(t)
    if m:
        t = t[m.end():]
    m = _HEADLINE_RE.match(t)
    if m:
        author, headline = m.group("author").strip(), m.group("headline").strip() or None
        t = t[m.end():]
    t = _RULE_RE.sub("", t, count=1)
    t = _TRAILER_RE.sub("", t)
    t = _NOISE_LINE_RE.sub("", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return (t or (text or "").strip()), headline, author
