"""Collector registry: builds Collector objects from config/sources.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml

from ..config import Settings
from .agent_reach import AgentReachCollector
from .base import Collector, CollectorError
from .github_api import GitHubIssuesCollector
from .hn_algolia import HNAlgoliaCollector
from .reddit_api import RedditAPICollector
from .rss_feed import RSSCollector

KINDS: dict[str, type[Collector]] = {
    c.kind: c
    for c in (HNAlgoliaCollector, RedditAPICollector, GitHubIssuesCollector, RSSCollector, AgentReachCollector)
}


def load_sources(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data.get("sources", [])


def build_collectors(settings: Settings, only: list[str] | None = None) -> list[Collector]:
    out: list[Collector] = []
    for src in load_sources(settings.sources_file):
        if not src.get("enabled", False):
            continue
        if only and src["name"] not in only:
            continue
        kind = src["kind"]
        if kind not in KINDS:
            raise CollectorError(f"unknown collector kind '{kind}' for source {src['name']}")
        out.append(KINDS[kind](src["name"], src.get("options", {}), settings))
    return out


__all__ = ["Collector", "CollectorError", "KINDS", "build_collectors", "load_sources"]
