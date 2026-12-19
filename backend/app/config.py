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

    # Gemini (Google AI Studio) buyer-intent filter between heuristics and Groq
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_enabled: bool = True            # used when GEMINI_API_KEY is set; false = skip the Gemini stage
    gemini_temperature: float = 0.1
    gemini_max_retries: int = 4            # retries on 429 / 5xx, exponential backoff
    gemini_backoff_seconds: float = 2.0    # first backoff delay; doubles each retry (max 60 s)
    gemini_max_workers: int = 5            # concurrent Gemini requests in bulk runs
    gemini_min_interval_seconds: float = 0.0  # extra spacing between requests (e.g. 6 for 10 RPM)
    gemini_timeout: float = 30.0

    # Exa Search API with your own key (LinkedIn posts at volume; Agent-Reach's keyless Exa is rate-limited)
    exa_api_key: str = ""
    exa_base_url: str = "https://api.exa.ai"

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
    groq_max_concurrency: int = 1              # Groq calls in flight at once, process-wide
    groq_reasoning_effort: str = "low"         # gpt-oss models only: low|medium|high (fewer hidden tokens)
    groq_daily_token_budget: int = 0           # stop calling Groq after this many tokens per UTC day (0 = off)
    groq_batch_size: int = 5                   # leads per classification request (1 = one request per lead)
    groq_batch_max_input_tokens: int = 6000    # keep each batched prompt under this (estimated)
    groq_max_post_chars: int = 2500            # post text sent to Groq is cut to this many characters

    scoring_backend: str = "llm"    # llm (Groq; error if no key) | heuristic | auto (Groq if key, else heuristic - logged)
    prefilter_enabled: bool = True  # stage-1 heuristic gate before Groq (false = every post goes to Groq)
    heuristic_min_score: int = 35   # stage-1 score (0-100) a post needs to be sent to Groq; adjustable in the dashboard
    qualify_threshold: float = 0.6  # weighted score >= 60/100 (and evidence verified) => "qualified"
    uncertain_threshold: float = 0.4  # 40..59, or ambiguous intent => "uncertain"
    min_confidence: float = 0.6       # LLM confidence below this => "uncertain", never "qualified"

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


def env_diagnostics(settings: Settings | None = None) -> dict:
    """Where configuration comes from - never returns secret values.

    Settings are read from (highest priority first) process environment variables,
    then backend/.env. backend/.env.example is a template and is NEVER loaded."""
    import os
    import re

    s = settings or get_settings()
    env_file = BACKEND_DIR / ".env"
    example = BACKEND_DIR / ".env.example"
    out = {
        "env_file": str(env_file),
        "env_file_exists": env_file.is_file(),
        "groq_key_loaded": bool(s.groq_api_key),
        "groq_key_from_process_env": bool(os.environ.get("GROQ_API_KEY")),
        "groq_key_looks_valid": bool(re.fullmatch(r"gsk_[A-Za-z0-9]{20,}", s.groq_api_key or "")),
        "groq_model": s.groq_model,
        "scoring_backend": s.scoring_backend,
        "warnings": [],
    }
    if example.is_file():
        txt = example.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"^\s*GROQ_API_KEY\s*=\s*gsk_[A-Za-z0-9]{10,}", txt, re.M):
            out["warnings"].append(
                "A real-looking GROQ_API_KEY is in backend/.env.example. That file is only a template and is "
                "never loaded (and may get committed). Move the key to backend/.env and blank it in .env.example.")
    if not out["env_file_exists"]:
        out["warnings"].append(f"{env_file} does not exist: copy .env.example to .env and fill it in.")
    if not out["groq_key_loaded"]:
        out["warnings"].append("GROQ_API_KEY is empty, so Groq is never called.")
    elif not out["groq_key_looks_valid"]:
        out["warnings"].append("GROQ_API_KEY does not look like a Groq key (gsk_...); check for quotes or spaces.")
    return out
