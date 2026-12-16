"""FastAPI entry point.  Run:  uvicorn app.main:app --reload"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.routes import router
from .config import get_settings
from .db import get_db

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    db = get_db()  # connect + ensure indexes at startup
    from .pipeline.progress import mark_interrupted

    stale = mark_interrupted(db)  # runs cut off by a previous shutdown
    if stale:
        logging.getLogger(__name__).warning("%s run(s) were interrupted by the last shutdown", stale)
    if s.demo_seed:
        from .demo import seed
        from .scoring.service import score_pending

        logging.getLogger(__name__).info("demo seed: %s", seed(db, s))
        if s.scoring_backend == "llm" and not s.groq_api_key:
            logging.getLogger(__name__).warning(
                "demo seed: GROQ_API_KEY not set - demo leads are scored with the heuristic (explicit, demo only)")
            score_pending(db, s.model_copy(update={"scoring_backend": "heuristic"}))
        else:
            score_pending(db, s)
    from .config import env_diagnostics
    for w in env_diagnostics(s)["warnings"]:
        logging.getLogger("leadgen.config").warning(w)
    sched = None
    if s.scheduler_enabled:
        from .scheduler import start_scheduler

        sched = start_scheduler(s)
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Lead Discovery & Scoring API", version="0.4.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in get_settings().cors_origins.split(",") if o.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(router)
