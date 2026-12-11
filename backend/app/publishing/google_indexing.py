"""Google indexing: the Indexing API where Google allows it, Search Console otherwise.

Google's Indexing API may ONLY be used for pages that carry JobPosting
structured data, or BroadcastEvent embedded in a VideoObject (livestreams).
It is not for blog posts or ordinary pages, so this module:

  1. Indexing API (URL_UPDATED notification) - only when the content declares
     schema_type JobPosting / BroadcastEvent AND (by default) the live page is
     fetched and its JSON-LD really contains that type.
  2. Everything else - Search Console workflow:
       * (re)submit the site's sitemap through the Search Console API
         (GOOGLE_SEARCH_CONSOLE_SITE + GOOGLE_SITEMAP_URL), and
       * read the URL's current index status with the URL Inspection API,
       * then return a manual task: "Request indexing" in the Search Console UI
         is the only official per-URL request for normal pages; it has no API.
     (The old sitemap "ping" endpoint was retired by Google and is not used.)

Setup: create a service account, download its JSON key (GOOGLE_SERVICE_ACCOUNT_FILE),
enable "Web Search Indexing API" and "Google Search Console API" in the Cloud
project, and add the service account's e-mail as an OWNER of the property in
Search Console (required for the Indexing API; Full user suffices for sitemaps).
Default quota: 200 publish requests/day per project.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Callable, Iterable, Optional
from urllib.parse import quote

import httpx

from .base import ContentItem, PublishError, Publisher, PublishResult, PublishStatus

log = logging.getLogger(__name__)

INDEXING_URL = "https://indexing.googleapis.com/v3/urlNotifications:publish"
SITEMAP_URL = "https://www.googleapis.com/webmasters/v3/sites/{site}/sitemaps/{feed}"
INSPECT_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
SCOPE_INDEXING = "https://www.googleapis.com/auth/indexing"
SCOPE_WEBMASTERS = "https://www.googleapis.com/auth/webmasters"
ELIGIBLE_TYPES = {"JobPosting", "BroadcastEvent"}

_LDJSON_RE = re.compile(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.I | re.S)


def _types(node) -> Iterable[str]:
    if isinstance(node, dict):
        t = node.get("@type")
        for x in (t if isinstance(t, list) else [t]):
            if isinstance(x, str):
                yield x
        for v in node.values():
            yield from _types(v)
    elif isinstance(node, list):
        for v in node:
            yield from _types(v)


def structured_data_types(html: str) -> set[str]:
    found: set[str] = set()
    for block in _LDJSON_RE.findall(html or ""):
        try:
            found |= set(_types(json.loads(block.strip())))
        except ValueError:
            continue
    return found


def service_account_token_provider(key_file: str) -> Callable[[list[str]], str]:
    """OAuth2 access tokens for a service account (google-auth library)."""
    cache: dict = {}

    def get(scopes: list[str]) -> str:
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        key = tuple(sorted(scopes))
        creds = cache.get(key)
        if creds is None:
            creds = service_account.Credentials.from_service_account_file(key_file, scopes=list(scopes))
            cache[key] = creds
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    return get


class GoogleIndexingPublisher(Publisher):
    name = "google"
    label = "Google Indexing / Search Console"

    def __init__(self, settings, http: httpx.Client | None = None,
                 token_provider: Callable[[list[str]], str] | None = None):
        super().__init__(settings, http)
        self._token_provider = token_provider

    def missing_config(self) -> list[str]:
        s, m = self.s, []
        if not s.google_enabled:
            m.append("GOOGLE_ENABLED=true")
        if not s.google_service_account_file and self._token_provider is None:
            m.append("GOOGLE_SERVICE_ACCOUNT_FILE")
        elif s.google_service_account_file and self._token_provider is None \
                and not os.path.isfile(s.google_service_account_file):
            m.append(f"GOOGLE_SERVICE_ACCOUNT_FILE (file not found: {s.google_service_account_file})")
        return m

    def enabled(self) -> bool:
        return not self.missing_config()

    def token(self, scopes: list[str]) -> str:
        if self._token_provider is None:
            self._token_provider = service_account_token_provider(self.s.google_service_account_file)
        try:
            return self._token_provider(scopes)
        except ImportError as exc:
            raise PublishError("google-auth is not installed (pip install -r requirements.txt)") from exc
        except Exception as exc:  # google.auth.exceptions.* - bad key, clock skew, network
            raise PublishError(f"Google service-account authentication failed: {exc}", retryable=True) from exc

    # -- eligibility ------------------------------------------------------
    def eligibility(self, item: ContentItem) -> tuple[bool, str]:
        if not item.url:
            return False, "content has no URL"
        if item.schema_type not in ELIGIBLE_TYPES:
            return False, (f"schema_type '{item.schema_type}' is not eligible for the Indexing API "
                           f"(only JobPosting or BroadcastEvent-in-VideoObject pages are)")
        if not self.s.google_verify_structured_data:
            return True, "declared schema_type (page not verified)"
        try:
            r = self.http.get(item.url)
        except httpx.HTTPError as exc:
            return False, f"could not fetch the page to verify structured data: {exc}"
        if r.status_code != 200:
            return False, f"page returned HTTP {r.status_code}"
        types = structured_data_types(r.text)
        if not types & ELIGIBLE_TYPES:
            return False, f"page JSON-LD has no JobPosting/BroadcastEvent (found: {sorted(types) or 'none'})"
        return True, f"page JSON-LD contains {sorted(types & ELIGIBLE_TYPES)}"

    def prepare(self, item: ContentItem) -> dict:
        eligible, why = self.eligibility(item)
        if eligible:
            return {"route": "indexing_api", "why": why, "body": {"url": item.url, "type": "URL_UPDATED"}}
        return {"route": "search_console", "why": why, "url": item.url,
                "site": self.s.google_search_console_site or None, "sitemap": self.s.google_sitemap_url or None}

    # -- network ----------------------------------------------------------
    def _post_json(self, url: str, body: dict, scope: str, what: str) -> dict:
        try:
            r = self.http.post(url, json=body, headers={"Authorization": f"Bearer {self.token([scope])}"})
        except httpx.HTTPError as exc:
            raise PublishError(f"Google {what}: network error {exc}", retryable=True) from exc
        return self._check(r, what)

    def _check(self, r: httpx.Response, what: str) -> dict:
        if r.status_code in (200, 204):
            return r.json() if r.content else {}
        try:
            err = r.json().get("error") or {}
        except ValueError:
            err = {"message": r.text[:300]}
        msg = err.get("message") or f"HTTP {r.status_code}"
        detail = {"http_status": r.status_code, "status": err.get("status")}
        if r.status_code == 429:
            raise PublishError(f"Google {what}: quota exceeded ({msg})", retryable=True, detail=detail)
        if r.status_code == 403:
            raise PublishError(f"Google {what}: permission denied - add the service account as an owner of "
                               f"the Search Console property and enable the API ({msg})", detail=detail)
        raise PublishError(f"Google {what}: {msg}", retryable=r.status_code >= 500, detail=detail)

    def send(self, item: ContentItem, prepared: dict) -> PublishResult:
        if prepared["route"] == "indexing_api":
            body = self._post_json(INDEXING_URL, prepared["body"], SCOPE_INDEXING, "Indexing API")
            meta = body.get("urlNotificationMetadata") or {}
            return PublishResult(self.name, PublishStatus.SUBMITTED, external_id=meta.get("url") or item.url,
                                 external_url=item.url, detail={"route": "indexing_api", "response": meta})
        return self._search_console(item, prepared)

    def _search_console(self, item: ContentItem, prepared: dict) -> PublishResult:
        site, sitemap = self.s.google_search_console_site, self.s.google_sitemap_url
        detail: dict = {"route": "search_console", "indexing_api_not_used_because": prepared["why"]}
        if site and sitemap:
            url = SITEMAP_URL.format(site=quote(site, safe=""), feed=quote(sitemap, safe=""))
            try:
                r = self.http.put(url, headers={"Authorization": f"Bearer {self.token([SCOPE_WEBMASTERS])}"})
                self._check(r, "sitemap submit")
                detail["sitemap_submitted"] = sitemap
            except PublishError as exc:
                detail["sitemap_error"] = str(exc)
                log.warning("sitemap submit failed: %s", exc)
        if site and item.url:
            try:
                res = self._post_json(INSPECT_URL, {"inspectionUrl": item.url, "siteUrl": site},
                                      SCOPE_WEBMASTERS, "URL inspection")
                idx = (res.get("inspectionResult") or {}).get("indexStatusResult") or {}
                detail["inspection"] = {k: idx.get(k) for k in ("verdict", "coverageState", "lastCrawlTime",
                                                                "indexingState", "robotsTxtState")}
            except PublishError as exc:
                detail["inspection_error"] = str(exc)
        if (detail.get("inspection") or {}).get("verdict") == "PASS":
            return PublishResult(self.name, PublishStatus.SUBMITTED, external_url=item.url,
                                 detail={**detail, "note": "URL is already indexed"})
        detail["manual_steps"] = [
            "Open Google Search Console for the property" + (f" {site}" if site else ""),
            f"Paste {item.url} into the URL Inspection bar",
            "Click 'Request indexing' (Google offers no API for this on normal pages)",
            "Make sure the page is linked from your sitemap and internal pages",
        ]
        if not site:
            detail["hint"] = "set GOOGLE_SEARCH_CONSOLE_SITE and GOOGLE_SITEMAP_URL to automate the sitemap step"
        return PublishResult(self.name, PublishStatus.MANUAL_REQUIRED, external_url=item.url, detail=detail)
