"""Publisher interface shared by every distribution platform.

Each platform is an independent module that is enabled and configured on its
own (PLATFORM_ENABLED + its credentials). A failure on one platform never
stops the others (see service.distribute).

Life cycle of one publish attempt:
    prepare(item)  -> payload preview (also what DRY RUN records; no network)
    send(item, prepared) -> PublishResult    (only when PUBLISH_DRY_RUN=false)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import httpx

from ..config import Settings


class PublishStatus:
    PUBLISHED = "published"              # live on the platform
    SUBMITTED = "submitted"              # accepted for processing (e.g. Google indexing notification)
    DRY_RUN = "dry_run"                  # payload built and logged, nothing sent
    MANUAL_REQUIRED = "manual_required"  # a person must finish it (workflow + copy provided)
    NOT_ELIGIBLE = "not_eligible"        # platform rules do not allow this content
    SKIPPED = "skipped"                  # disabled / not configured / already published
    FAILED = "failed"

    DONE = {PUBLISHED, SUBMITTED}


@dataclass
class ContentItem:
    id: str
    title: str
    body: str = ""
    url: Optional[str] = None
    media_urls: list[str] = field(default_factory=list)
    schema_type: Optional[str] = None             # e.g. "JobPosting", "BroadcastEvent", "BlogPosting"
    variants: dict[str, dict] = field(default_factory=dict)  # platform -> {"title","text","tags"}

    @classmethod
    def from_doc(cls, doc: dict) -> "ContentItem":
        return cls(id=str(doc["_id"]), title=doc.get("title") or "", body=doc.get("body") or "",
                   url=doc.get("url"), media_urls=list(doc.get("media_urls") or []),
                   schema_type=doc.get("schema_type"), variants=dict(doc.get("variants") or {}))

    def text_for(self, platform: str) -> str:
        v = self.variants.get(platform) or {}
        return (v.get("text") or self.body or self.title).strip()


@dataclass
class PublishResult:
    platform: str
    status: str
    external_id: Optional[str] = None
    external_url: Optional[str] = None
    error: Optional[str] = None
    retryable: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    def to_doc(self) -> dict:
        return asdict(self)


class PublishError(RuntimeError):
    def __init__(self, message: str, retryable: bool = False, detail: dict | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.detail = detail or {}


class Publisher(ABC):
    name: str = ""
    label: str = ""
    automated: bool = True   # False = manual workflow only

    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.s = settings
        self._http = http

    @property
    def http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(timeout=self.s.http_timeout, follow_redirects=True,
                                      headers={"User-Agent": self.s.user_agent})
        return self._http

    @abstractmethod
    def enabled(self) -> bool: ...

    @abstractmethod
    def missing_config(self) -> list[str]: ...

    @abstractmethod
    def prepare(self, item: ContentItem) -> dict: ...

    @abstractmethod
    def send(self, item: ContentItem, prepared: dict) -> PublishResult: ...

    def status(self) -> dict:
        return {"platform": self.name, "label": self.label, "enabled": self.enabled(),
                "automated": self.automated, "missing_config": self.missing_config()}


def redact(payload: Any) -> Any:
    """Strip secrets from a payload before it is stored or logged."""
    secret_keys = {"access_token", "appsecret_proof", "authorization", "oauth_signature", "token"}
    if isinstance(payload, dict):
        return {k: ("***" if k.lower() in secret_keys else redact(v)) for k, v in payload.items()}
    if isinstance(payload, list):
        return [redact(v) for v in payload]
    return payload
