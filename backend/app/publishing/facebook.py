"""Facebook Page publishing via the Graph API.

  POST /{page-id}/feed     message (+ link)       text / link posts
  POST /{page-id}/photos   url + caption          image posts

Requirements (Meta):
  * a Page access token for a Page you manage, from a user who granted
    pages_manage_posts and pages_read_engagement (App Review is needed before
    the app can be used by people who are not app admins/developers/testers);
  * tokens: exchange a short-lived USER token for a long-lived one, then read
    the PAGE token from /me/accounts. A Page token obtained from a long-lived
    user token does not expire (until the password changes / access is revoked).
    See scripts/facebook_token.py, which wraps the helpers below.
  * FACEBOOK_APP_SECRET, when set, adds appsecret_proof to every call
    (recommended: enable "Require App Secret" in the app settings).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Optional

import httpx

from .base import ContentItem, PublishError, Publisher, PublishResult, PublishStatus

log = logging.getLogger(__name__)

GRAPH = "https://graph.facebook.com"
REQUIRED_SCOPES = {"pages_manage_posts", "pages_read_engagement"}
RATE_LIMIT_CODES = {4, 17, 32, 613, 80001}
TRANSIENT_CODES = {1, 2}
PERMISSION_CODES = {10} | set(range(200, 300))


def appsecret_proof(token: str, app_secret: str) -> str:
    return hmac.new(app_secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def graph_error(r: httpx.Response, what: str) -> PublishError:
    try:
        err = r.json().get("error") or {}
    except ValueError:
        err = {"message": r.text[:300]}
    code, sub = err.get("code"), err.get("error_subcode")
    msg = err.get("message") or f"HTTP {r.status_code}"
    detail = {"http_status": r.status_code, "code": code, "subcode": sub, "fbtrace_id": err.get("fbtrace_id")}
    if code == 190:
        return PublishError(f"Facebook {what}: access token invalid or expired - regenerate the Page token "
                            f"(scripts/facebook_token.py) ({msg})", detail=detail)
    if code in RATE_LIMIT_CODES:
        return PublishError(f"Facebook {what}: rate limited ({msg})", retryable=True, detail=detail)
    if code in PERMISSION_CODES:
        return PublishError(f"Facebook {what}: missing permission - the Page token needs "
                            f"{', '.join(sorted(REQUIRED_SCOPES))} ({msg})", detail=detail)
    if code == 368:
        return PublishError(f"Facebook {what}: blocked by Facebook for policy reasons ({msg})", detail=detail)
    if code == 506:
        return PublishError(f"Facebook {what}: duplicate post ({msg})", detail=detail)
    return PublishError(f"Facebook {what}: {msg}", retryable=code in TRANSIENT_CODES or r.status_code >= 500,
                        detail=detail)


class FacebookPublisher(Publisher):
    name = "facebook"
    label = "Facebook Page"

    def missing_config(self) -> list[str]:
        s, m = self.s, []
        if not s.facebook_enabled:
            m.append("FACEBOOK_ENABLED=true")
        if not s.facebook_page_id:
            m.append("FACEBOOK_PAGE_ID")
        if not s.facebook_page_access_token:
            m.append("FACEBOOK_PAGE_ACCESS_TOKEN")
        return m

    def enabled(self) -> bool:
        return not self.missing_config()

    @property
    def base(self) -> str:
        return f"{GRAPH}/{self.s.facebook_graph_version}"

    def _auth_params(self, token: Optional[str] = None) -> dict:
        token = token or self.s.facebook_page_access_token
        p = {"access_token": token}
        if self.s.facebook_app_secret:
            p["appsecret_proof"] = appsecret_proof(token, self.s.facebook_app_secret)
        return p

    def prepare(self, item: ContentItem) -> dict:
        message = item.text_for("facebook")
        if item.media_urls and not item.url:
            return {"endpoint": f"/{self.s.facebook_page_id}/photos",
                    "data": {"url": item.media_urls[0], "caption": message}}
        data = {"message": message}
        if item.url:
            data["link"] = item.url
        return {"endpoint": f"/{self.s.facebook_page_id}/feed", "data": data}

    def send(self, item: ContentItem, prepared: dict) -> PublishResult:
        try:
            r = self.http.post(self.base + prepared["endpoint"], data={**prepared["data"], **self._auth_params()})
        except httpx.TimeoutException as exc:
            raise PublishError("Facebook: request timed out", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise PublishError(f"Facebook: network error {exc}", retryable=True) from exc
        if r.status_code != 200:
            raise graph_error(r, "publish")
        body = r.json()
        post_id = body.get("post_id") or body.get("id")
        return PublishResult(self.name, PublishStatus.PUBLISHED, external_id=post_id,
                             external_url=f"https://www.facebook.com/{post_id}" if post_id else None,
                             detail={"photo_id": body.get("id")} if body.get("post_id") else {})

    # -- token management -----------------------------------------------
    def exchange_long_lived_user_token(self, short_lived_user_token: str) -> dict:
        s = self.s
        if not (s.facebook_app_id and s.facebook_app_secret):
            raise PublishError("FACEBOOK_APP_ID and FACEBOOK_APP_SECRET are required for the token exchange")
        r = self.http.get(f"{self.base}/oauth/access_token", params={
            "grant_type": "fb_exchange_token", "client_id": s.facebook_app_id,
            "client_secret": s.facebook_app_secret, "fb_exchange_token": short_lived_user_token})
        if r.status_code != 200:
            raise graph_error(r, "token exchange")
        return r.json()  # {"access_token", "token_type", "expires_in"}

    def page_tokens(self, user_token: str) -> list[dict]:
        r = self.http.get(f"{self.base}/me/accounts",
                          params={"fields": "id,name,access_token,tasks", **self._auth_params(user_token)})
        if r.status_code != 200:
            raise graph_error(r, "list pages")
        return r.json().get("data", [])

    def debug_token(self, token: Optional[str] = None) -> dict:
        """Validity, expiry and scopes of a token (needs app id + secret)."""
        s = self.s
        if not (s.facebook_app_id and s.facebook_app_secret):
            raise PublishError("FACEBOOK_APP_ID and FACEBOOK_APP_SECRET are required to inspect tokens")
        r = self.http.get(f"{self.base}/debug_token", params={
            "input_token": token or s.facebook_page_access_token,
            "access_token": f"{s.facebook_app_id}|{s.facebook_app_secret}"})
        if r.status_code != 200:
            raise graph_error(r, "debug token")
        data = r.json().get("data", {})
        scopes = set(data.get("scopes") or [])
        return {"is_valid": data.get("is_valid", False), "type": data.get("type"),
                "expires_at": data.get("expires_at"), "profile_id": data.get("profile_id"),
                "scopes": sorted(scopes), "missing_scopes": sorted(REQUIRED_SCOPES - scopes)}
