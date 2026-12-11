import mongomock
import pytest

from app.config import Settings
from app.db import ensure_indexes


@pytest.fixture
def settings(tmp_path):
    return Settings(use_mongomock=True, scheduler_enabled=False, recency_days=30,
                    reddit_client_id="id", reddit_client_secret="secret", scoring_backend="heuristic",
                    _env_file=None)


@pytest.fixture
def db():
    d = mongomock.MongoClient(tz_aware=True)["test"]
    ensure_indexes(d)
    return d
