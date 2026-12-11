"""Application settings, loaded from environment variables / a .env file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # --- storage -------------------------------------------------------
    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db: str = "leadgen"
    use_mongomock: bool = False  # in-memory DB for demos/tests without a Mongo server
    demo_seed: bool = False      # load synthetic demo leads at startup (empty DB only)

    # --- lead sources --------------------------------------------------
    sources_file: Path = BACKEND_DIR / "config" / "sources.yaml"
    recency_days: int = 30          # leads older than this are rejected as stale
    http_timeout: float = 20.0
    user_agent: str = "fydp-leadgen/0.1 (academic project; contact via repository)"

    # Reddit official API (free "script" app: https://www.reddit.com/prefs/apps)
    reddit_client_id: str = ""
    reddit_client_secret: str = ""
    reddit_username: str = ""

    # GitHub REST API (optional token raises the rate limit from 60 to 5000/h)
    github_token: str = ""

    # Agent-Reach CLI (https://github.com/Panniantong/Agent-Reach)
    agent_reach_bin: str = "agent-reach"
    agent_reach_timeout: float = 90.0

    # --- scheduler -----------------------------------------------------
    scheduler_enabled: bool = True
    collect_interval_minutes: int = 180
    score_interval_minutes: int = 30

    # --- AI scoring (Ollama, local) ------------------------------------
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"
    ollama_timeout: float = 120.0
    scoring_backend: str = "auto"   # auto | llm | heuristic
    qualify_threshold: float = 0.6  # score >= threshold => "qualified"

    # Agency profile used by the scoring rubric
    agency_services: str = (
        "full-stack web apps, mobile apps (Flutter/React Native), REST APIs, "
        "cloud deployment, AI/ML integration, chatbots"
    )

    cors_origins: str = "http://localhost:5173"


@lru_cache
def get_settings() -> Settings:
    return Settings()
