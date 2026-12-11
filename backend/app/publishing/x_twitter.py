"""X (Twitter) publishing via the official X API v2.

Endpoints
  POST {X_API_BASE}/2/tweets          create a post (text, optional media ids)
  POST {X_API_BASE}/2/media/upload    simple image upload (JPG/PNG/GIF/WEBP, <= 5 MB)

Authentication (user context is required to post; an app-only bearer token cannot):
  * X_OAUTH2_USER_TOKEN - OAuth 2.0 user access token with tweet.write (+ media.write
    for images, users.read, offline.access to refresh), or
  * X_API_KEY / X_API_SECRET / X_ACCESS_TOKEN / X_ACCESS_TOKEN_SECRET - OAuth 1.0a
    user context of the posting account (app must have Read and Write permission).

Access tier / pricing and rate limits are set by X and change over time; a
402/403/429 is reported with X's own message.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from typing import Optional
from urllib.parse import quote, urlsplit, urlunsplit, parse_qsl

import httpx

from ..content.generator import X_MAX, fit_x, x_weighted_length
from .base import ContentItem, PublishError, Publisher, PublishResult, PublishStatus

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def _pct(s: str) -> str:
    return quote(str(s), safe="~")


def oauth1_header(method: str, url: str, consumer_key: str, consumer_secret: str, token: str,
                  token_secret: str, params: Optional[dict] = None, nonce: Optional[str] = None,
                  timestamp: Optional[str] = None) -> str:
    """RFC 5849 HMAC-SHA1 Authorization header. `params` = query + form-encoded body
    parameters (a JSON or multipart body is not part of the signature)."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    base_url = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))
    oauth = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    all_params = {**query, **(params or {}), **oauth}
    param_str = "&".join(f"{k}={v}" for k, v in sorted((_pct(k), _pct(v)) for k, v in all_params.items()))
    base = "&".join([method.upper(), _pct(base_url), _pct(param_str)])
    key = f"{_pct(consumer_secret)}&{_pct(token_secret)}"
    oauth["oauth_signature"] = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(oauth.items()))


class XPublisher(Publisher):
    name = "x"
    label = "X (Twitter)"

    def _oauth1_ready(self) -> bool:
        s = self.s
        return all([s.x_api_key, s.x_api_secret, s.x_access_token, s.x_access_token_secret])

    def missing_config(self) -> list[str]:
        missing = [] if self.s.x_enabled else ["X_ENABLED=true"]
        if not (self.s.x_oauth2_user_token or self._oauth1_ready()):
            missing.append("X_OAUTH2_USER_TOKEN or X_API_KEY/X_API_SECRET/X_ACCESS_TOKEN/X_ACCESS_TOKEN_SECRET")
        return missing

    def enabled(self) -> bool:
        return not self.missing_config()

    def _auth(self, method: str, url: str, form: Optional[dict] = None) -> dict:
        if self.s.x_oauth2_user_token:
            return {"Authorization": f"Bearer {self.s.x_oauth2_user_token}"}
        s = self.s
        return {"Authorization": oauth1_header(method, url, s.x_api_key, s.x_api_secret,
                                               s.x_access_token, s.x_access_token_secret, form)}

    def prepare(self, item: ContentItem) -> dict:
        text = self.text(item)
        return {"text": text, "weighted_length": x_weighted_length(text), "media_urls": item.media_urls[:4]}

    def text(self, item: ContentItem) -> str:
        v = item.variants.get("x") or {}
        base = v.get("text") or (f"{item.title}" if item.title else item.body)
        return fit_x(base, item.url)

    # -- network --------------------------------------------------------
    def _raise_for(self, r: httpx.Response, what: str) -> None:
        if r.status_code < 300:
            return
        try:
            body = r.json()
        except ValueError:
            body = {"detail": r.text[:300]}
        msg = body.get("detail") or body.get("title") or (body.get("errors") or [{}])[0].get("message") or str(body)[:300]
        detail = {"http_status": r.status_code, "x_error": body}
        if r.status_code == 429:
            detail["rate_limit_reset"] = r.headers.get("x-rate-limit-reset")
            raise PublishError(f"X {what}: rate limited ({msg})", retryable=True, detail=detail)
        if r.status_code == 401:
            raise PublishError(f"X {what}: authentication failed - check the user token / OAuth keys ({msg})",
                               detail=detail)
        if r.status_code == 402:
            raise PublishError(f"X {what}: payment / credits required by your X API plan ({msg})", detail=detail)
        if r.status_code == 403:
            raise PublishError(f"X {what}: forbidden - app needs write permission/scope, or duplicate "
                               f"content ({msg})", detail=detail)
        raise PublishError(f"X {what}: HTTP {r.status_code} ({msg})", retryable=r.status_code >= 500,
                           detail=detail)

    def upload_image(self, media_url: str) -> str:
        try:
            img = self.http.get(media_url)
        except httpx.HTTPError as exc:
            raise PublishError(f"could not download media {media_url}: {exc}", retryable=True) from exc
        ctype = (img.headers.get("content-type") or "").split(";")[0].strip().lower()
        if img.status_code != 200 or ctype not in IMAGE_TYPES:
            raise PublishError(f"media {media_url}: not a supported image (HTTP {img.status_code}, {ctype})")
        if len(img.content) > MAX_IMAGE_BYTES:
            raise PublishError(f"media {media_url}: larger than 5 MB")
        url = f"{self.s.x_api_base}/2/media/upload"
        form = {"media_category": "tweet_image"}
        name = urlsplit(media_url).path.rsplit("/", 1)[-1] or "image"
        r = self.http.post(url, headers=self._auth("POST", url), data=form,
                           files={"media": (name, img.content, ctype)})
        self._raise_for(r, "media upload")
        data = r.json().get("data") or r.json()
        media_id = data.get("id") or data.get("media_id_string") or data.get("media_id")
        if not media_id:
            raise PublishError("X media upload: no media id in response", detail={"response": r.json()})
        return str(media_id)

    def send(self, item: ContentItem, prepared: dict) -> PublishResult:
        text = prepared["text"]
        if x_weighted_length(text) > X_MAX:
            raise PublishError(f"post is {x_weighted_length(text)} weighted characters (max {X_MAX})")
        payload: dict = {"text": text}
        media_ids = [self.upload_image(u) for u in prepared.get("media_urls", [])]
        if media_ids:
            payload["media"] = {"media_ids": media_ids}
        url = f"{self.s.x_api_base}/2/tweets"
        try:
            r = self.http.post(url, headers=self._auth("POST", url), json=payload)
        except httpx.TimeoutException as exc:
            raise PublishError("X: request timed out", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise PublishError(f"X: network error {exc}", retryable=True) from exc
        self._raise_for(r, "create post")
        data = r.json().get("data") or {}
        post_id = str(data.get("id") or "")
        return PublishResult(self.name, PublishStatus.PUBLISHED, external_id=post_id,
                             external_url=f"https://x.com/i/web/status/{post_id}" if post_id else None,
                             detail={"media_ids": media_ids})
