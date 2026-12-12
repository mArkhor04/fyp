"""APScheduler jobs: periodic collection and scoring (proposal Stage 2)."""

from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from .config import Settings
from .collectors.agent_reach import AgentReachClient
from .db import get_db
from .enrichment.agent import enrich_qualified
from .pipeline.ingest import run_collection
from .scoring.service import score_pending

log = logging.getLogger(__name__)


def _collect_job(settings: Settings) -> None:
    rep = run_collection(get_db(), settings)
    log.info("collection run: %s", rep.totals())


def _score_job(settings: Settings) -> None:
    from .llm import LLMError

    db = get_db()
    try:
        log.info("scoring run: %s", score_pending(db, settings))
    except LLMError as exc:  # e.g. GROQ_API_KEY missing: leads stay pending, say so loudly
        log.error("scheduled scoring did not run: %s", exc)
        return
    # Agent-Reach enrichment agent: find published emails for newly qualified leads
    if AgentReachClient(settings.agent_reach_bin).available():
        log.info("enrichment run (agent-reach web read): %s", enrich_qualified(db, settings))


def start_scheduler(settings: Settings) -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone="UTC", job_defaults={"coalesce": True, "max_instances": 1})
    sched.add_job(_collect_job, "interval", minutes=settings.collect_interval_minutes,
                  args=[settings], id="collect")
    sched.add_job(_score_job, "interval", minutes=settings.score_interval_minutes,
                  args=[settings], id="score")
    sched.start()
    log.info("scheduler started: collect every %sm, score every %sm",
             settings.collect_interval_minutes, settings.score_interval_minutes)
    return sched
