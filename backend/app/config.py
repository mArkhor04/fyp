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
    recency_days: float = 30        # leads PUBLISHED longer ago than this are rejected (UTC)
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

    # --- LLM (Groq API) -------------------------------------------------
    # All LLM work (lead classification/scoring, content generation) goes
    # through Groq's official SDK. Keys live only in the environment / .env.
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"   # change without touching code
    groq_scoring_model: str = ""               # optional override for lead scoring
    groq_content_model: str = ""               # optional override for content generation
    groq_base_url: str = ""                    # optional (proxy / gateway); empty = SDK default
    groq_timeout: float = 60.0                 # seconds per request
    groq_max_retries: int = 3                  # SDK retries 429/5xx/connection errors with backoff
    groq_temperature: float = 0.0
    groq_max_tokens: int = 1200
    groq_min_interval_seconds: float = 0.0     # client-side spacing between calls (free-tier RPM)

    scoring_backend: str = "auto"   # auto (Groq if key set, else heuristic) | llm | heuristic
    qualify_threshold: float = 0.6  # weighted score >= 60/100 (and evidence verified) => "qualified"
    uncertain_threshold: float = 0.4  # 40..59, or ambiguous intent => "uncertain"
    min_confidence: float = 0.6       # LLM confidence below this => "uncertain", never "qualified"
    accept_employment_jobs: bool = False  # treat employee job ads as leads (default: no)

    # Agency profile used by the scoring rubric
    agency_services: str = (
        "website and web application development; mobile app development; AI and machine learning "
        "solutions; data science and data analytics; dashboards and business intelligence (Power BI, "
        "Tableau); automation and AI agent development; Python programming and custom software; data "
        "cleaning, processing and visualization"
    )

    # --- content distribution -----------------------------------------
    publish_dry_run: bool = True      # true: build + log payloads, send nothing (safe default)

    # X (Twitter) API v2 - needs a user-context token (app-only bearer cannot post)
    x_enabled: bool = False
    x_api_base: str = "https://api.x.com"
    x_oauth2_user_token: str = ""     # OAuth 2.0 user token with tweet.write (+ media.write)
    x_api_key: str = ""               # or OAuth 1.0a user context: consumer key/secret ...
    x_api_secret: str = ""
    x_access_token: str = ""          # ... + access token/secret of the posting account
    x_access_token_secret: str = ""

    # Facebook Pages (Graph API)
    facebook_enabled: bool = False
    facebook_graph_version: str = "v26.0"
    facebook_page_id: str = ""
    facebook_page_access_token: str = ""  # Page token with pages_manage_posts + pages_read_engagement
    facebook_app_id: str = ""             # optional: token debugging / long-lived exchange
    facebook_app_secret: str = ""         # optional: enables appsecret_proof on every call

    # Google (Indexing API for JobPosting/BroadcastEvent pages; Search Console otherwise)
    google_enabled: bool = False
    google_service_account_file: str = ""  # path to the service-account JSON key (never commit)
    google_search_console_site: str = ""   # e.g. "sc-domain:example.com" or "https://example.com/"
    google_sitemap_url: str = ""           # sitemap to (re)submit through the Search Console API
    google_verify_structured_data: bool = True  # fetch the page and confirm JobPosting/BroadcastEvent

    # Freelancing platforms: manual publishing workflow (no automated posting)
    freelance_platforms: str = "upwork,fiverr,freelancer"

    cors_origins: str = "http://localhost:5173"


@lru_cache
def get_settings() -> Settings:
    return Settings()
