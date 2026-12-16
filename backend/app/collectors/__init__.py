"""Collector registry: builds Collector objects from config/sources.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml

from ..config import Settings
from .agent_reach import AgentReachCollector
from .base import Collector, CollectorError
from .exa_search import ExaSearchCollector
from .github_api import GitHubIssuesCollector
from .hn_algolia import HNAlgoliaCollector
from .reddit_api import RedditAPICollector
from .rss_feed import RSSCollector

KINDS: dict[str, type[Collector]] = {
    c.kind: c
    for c in (HNAlgoliaCollector, RedditAPICollector, GitHubIssuesCollector, RSSCollector, AgentReachCollector, ExaSearchCollector)
}


def load_sources(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data.get("sources", [])


def build_collectors(settings: Settings, only: list[str] | None = None) -> list[Collector]:
    """Collectors for `only` (by name) or, when None, the sources enabled in sources.yaml."""
    return build_collectors_checked(settings, only, check_status=False)[0]


def build_collectors_checked(settings: Settings, only: list[str] | None = None,
                             check_status: bool = True) -> tuple[list[Collector], dict[str, str]]:
    """Return (collectors to run, {source name: why it cannot run}).

    `only` is the user's selection: sources are used whether or not they are
    enabled by default in sources.yaml, but unknown, blocked, unsupported or
    unconfigured sources are reported instead of run."""
    srcs = {s["name"]: s for s in load_sources(settings.sources_file)}
    names = [n for n, s in srcs.items() if s.get("enabled", False)] if only is None else list(dict.fromkeys(only))
    problems: dict[str, str] = {}
    statuses: dict[str, dict] = {}
    if check_status:
        from .catalog import lead_sources

        statuses = {e["id"]: e for e in lead_sources(settings)["sources"]}
    out: list[Collector] = []
    for name in names:
        src = srcs.get(name)
        if src is None:
            problems[name] = "unknown source (not in config/sources.yaml)"
            continue
        if src["kind"] not in KINDS:
            problems[name] = f"unknown collector kind '{src['kind']}'"
            continue
        st = statuses.get(name)
        if st is not None and st["status"] != "ready":
            problems[name] = f"{st['status']}: " + "; ".join(st.get("problems") or [])
            continue
        out.append(KINDS[src["kind"]](name, src.get("options", {}), settings))
    return out, problems


__all__ = ["Collector", "CollectorError", "KINDS", "build_collectors", "build_collectors_checked", "load_sources"]
