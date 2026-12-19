import json

import httpx
import mongomock
import pytest

from app.config import Settings
from app.db import ensure_indexes

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


@pytest.fixture
def settings(tmp_path):
    return Settings(use_mongomock=True, scheduler_enabled=False, recency_days=30,
                    reddit_client_id="id", reddit_client_secret="secret", scoring_backend="heuristic",
                    groq_api_key="", groq_max_retries=0, gemini_api_key="", publish_dry_run=True, _env_file=None)


@pytest.fixture
def db():
    d = mongomock.MongoClient(tz_aware=True)["test"]
    ensure_indexes(d)
    return d


def groq_reply(content, status: int = 200, model: str = "test-model") -> httpx.Response:
    """A Groq chat-completions HTTP response carrying `content` (dict -> JSON)."""
    if status != 200:
        return httpx.Response(status, json={"error": {"message": f"error {status}", "type": "x"}})
    text = content if isinstance(content, str) else json.dumps(content)
    return httpx.Response(200, json={
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


@pytest.fixture(autouse=True)
def _no_real_services(monkeypatch):
    """Never touch a real MongoDB, scheduler, Groq key or publishing account in tests."""
    from app.config import get_settings
    from app.db import get_db

    monkeypatch.setenv("USE_MONGOMOCK", "true")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("PUBLISH_DRY_RUN", "true")
    get_settings.cache_clear()
    get_db.cache_clear()
    from app.collectors import catalog
    from app.llm.groq_client import _Gate
    _Gate.wait_until = _Gate.last_call = 0.0
    catalog._CACHE.clear()
    yield
    get_settings.cache_clear()
    get_db.cache_clear()
