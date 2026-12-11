# Groq migration, lead-scoring redesign, recency fix and content distribution (Dec 2026)

## 1. Problems found in the existing code

| # | Area | Problem | Where |
|---|---|---|---|
| 1 | Recency | Agent-Reach sources stored **undated** posts by default (`allow_undated` defaulted to true for `agent_reach`, and `ar_web_dev_partner` set it explicitly) | `pipeline/ingest.py`, `config/sources.yaml` |
| 2 | Recency | Agent-Reach web-search results used the **search index's date** (Exa) as the publication date. That can be an index/crawl date, so old posts that were indexed recently passed as fresh | `collectors/agent_reach.py` |
| 3 | Recency | When a page was read, the search-index date still **took priority** over the page's own date (`published or page_date`) | `collectors/agent_reach.py` |
| 4 | Recency | RSS used `<updated>` when `<published>` was missing (an **edit date** used as the publication date) | `collectors/rss_feed.py` |
| 5 | Recency | The window was checked **only once, at ingest**. A lead that aged out later was still scored, sent to the LLM, displayed and exported | `scoring/service.py`, `api/routes.py` |
| 6 | Recency | Naive datetimes were assumed to be UTC (up to 14 h error near the boundary). Relative strings ("3 days ago") and other formats were not parsed, and aware/naive mixes could crash the comparison | `collectors/base.py` |
| 7 | Scoring | The rubric gave **30 of 100 points for "hiring"** but 70 for topic match, remote, budget and contact. A keyword-rich post with no hiring intent could still score highly. Job seekers were only capped at 5, not set to 0 | `scoring/llm.py` |
| 8 | Scoring | No verification of the model's answer: its own `score` was trusted, there was no ambiguity class, and no check that the claimed reason really appears in the post | `scoring/llm.py` |
| 9 | Scoring | The heuristic baseline was a bag of keywords. Any post mentioning "freelance", "remote" and "python" scored as a lead | `scoring/heuristic.py` |
| 10 | Scoring | When Ollama was down, every lead was silently scored by the heuristic and **never re-scored** by the LLM | `scoring/service.py` |
| 11 | Dedup | The same post reached through two sources (Reddit API and web search) was stored twice: there was no canonical-URL check | `pipeline/ingest.py` |
| 12 | Publishing | **The repository has no content-publishing or content-generation code at all.** The brief describes existing uploads to "certain platforms", but none exist here, so distribution was built new as a separate module | — |

## 2. What changed

**LLM → Groq** (`app/llm/`): one `GroqLLM` client on the official `groq` SDK. The model comes from `GROQ_MODEL`, with optional `GROQ_SCORING_MODEL` and `GROQ_CONTENT_MODEL` overrides. Failures map to typed errors: rate limit, timeout, unavailable, auth, model not found, invalid response. JSON mode is used, with one repair retry. An optional client-side request spacing setting helps on free tiers. The scoring service treats a transient Groq failure as "stop and retry next run", not as a silent downgrade.

**Recency** (`app/pipeline/recency.py`): one parser and one gate used at ingest, at scoring (before any LLM call), in the dashboard list and in both exports. Each item carries a `date_source`. Only `platform_created`, `feed_published` and `page_published` are trusted; `search_index`, `updated`, `retrieved` and a missing value are rejected. All dates are compared in UTC. When a date is imprecise, the gate assumes the oldest time it could mean, so imprecision never makes a post look newer than it is. Leads that age out are marked `expired`.

**Scoring** (`app/scoring/`):
* `llm.py`: a Groq prompt focused on intent ("who needs what"), using your client and job-seeker examples. It asks for an intent label, author role, five per-criterion point values, an exact hiring quote, a confidence and a reason. Post text is fenced off and marked as untrusted data.
* `assessment.py`: deterministic rules applied to every answer. It recomputes the weighted total itself (30/25/15/15/15). It sets the score to 0 for job seekers, non-hiring posts, non-technical requests, employee job ads (unless `ACCEPT_EMPLOYMENT_JOBS=true`) and stale posts. A post with no hiring intent gets 0 whatever its topic. A post becomes `uncertain` when its intent is ambiguous, the model's confidence is low, or the hiring quote is not found in the post word for word. `[For Hire]` and `SEEKING WORK` self-labels always win. The model's own recency or decision fields are ignored.
* `heuristic.py`: rewritten around intent phrases, and produces the same structure as the Groq scorer.
* Stored per lead: `score.assessment`, holding the classification, score, criteria, confidence, hiring evidence, reasoning, publication date, recency verdict, decision and reasons. The original text, `url`, `canonical_url` and `posted_at` stay on the lead. New statuses are `uncertain` and `expired`.

**Distribution** (`app/publishing/`, `app/content/`): X (API v2, OAuth 2.0 user token or OAuth 1.0a, image upload); Facebook Pages (Graph API v26.0, `appsecret_proof`, token debug/exchange helpers and `scripts/facebook_token.py`); Google (Indexing API only for verified JobPosting/BroadcastEvent pages, otherwise sitemap submission, URL Inspection and a manual "Request indexing" task); Upwork, Fiverr and Freelancer.com as manual workflows with copy that follows each platform's rules. Each platform is enabled on its own and fails on its own. Repeat requests are idempotent, `PUBLISH_DRY_RUN=true` is the default, and every attempt is logged and stored with secrets redacted. Groq writes the per-platform copy, and the code enforces the limits (X's 280 weighted characters; no contact details on marketplaces).

**Other**: cross-source dedup by canonical URL; one log line per rejected item (`leadgen.rejections`), per scoring decision (`leadgen.scoring`) and per publish attempt (`leadgen.publishing`); `GET /api/leads/export/all` (qualified leads with their classification); dashboard assessment panel and Publishing tab; Ollama removed from `docker-compose.yml`.

## 3. Configuring Groq

1. Create a key at https://console.groq.com/keys and put it in `backend/.env` as `GROQ_API_KEY=...`.
2. Pick a model from https://console.groq.com/docs/models and set `GROQ_MODEL`. The default `openai/gpt-oss-120b` is Groq's recommended replacement for the retired `llama-3.3-70b-versatile`. Any model that supports JSON mode works.
3. Check it: `python -m scripts.classify_text --examples` runs the client and job-seeker examples through Groq and prints how many came out as expected.
4. On a free tier, set `GROQ_MIN_INTERVAL_SECONDS` (for example `2.5`) and keep `GROQ_MAX_RETRIES=3`. If Groq is still rate-limited, the remaining leads are scored on the next run.

## 4. Configuring the integrations

Everything is off until enabled, and nothing is sent while `PUBLISH_DRY_RUN=true`. `GET /api/publishing/platforms` (or the Publishing tab) lists exactly what each platform still needs.

* **X**: create a project and app at developer.x.com with *Read and Write* permission. Either generate an OAuth 2.0 user token (scopes `tweet.write users.read media.write offline.access`) and set `X_OAUTH2_USER_TOKEN`, or set the four OAuth 1.0a values from the app's *Keys and tokens* tab. Then set `X_ENABLED=true`. Posting volume and price depend on your X API plan.
* **Facebook**: create a Meta app with the Pages use case. In Graph API Explorer, generate a user token with `pages_manage_posts` and `pages_read_engagement`, then run `python -m scripts.facebook_token page-token --user-token <token>` (this needs `FACEBOOK_APP_ID` and `FACEBOOK_APP_SECRET`). Copy the printed page ID and page token into `.env` and set `FACEBOOK_ENABLED=true`. `python -m scripts.facebook_token check` shows the token's validity and any missing scopes. Using the app for Pages you do not administer requires Meta App Review.
* **Google**: in Google Cloud, enable *Web Search Indexing API* and *Google Search Console API*, create a service account and download its JSON key. Keep the key outside the repo and set `GOOGLE_SERVICE_ACCOUNT_FILE` to its path. In Search Console, add the service account's email as an **Owner** of the property. Set `GOOGLE_SEARCH_CONSOLE_SITE`, `GOOGLE_SITEMAP_URL` and `GOOGLE_ENABLED=true`. Only content created with `schema_type` `JobPosting` or `BroadcastEvent`, whose live page really has that markup, goes to the Indexing API (default quota: 200 per day). Everything else gets a sitemap resubmission, an index-status check and a manual "Request indexing" task.
* **Upwork / Fiverr / Freelancer.com**: list them in `FREELANCE_PLATFORMS`. Publishing creates a task with copy and a checklist. A person posts it, then clicks *Mark done* and enters the URL (or calls `POST /api/publications/{id}/complete`).

## 5. Running and testing

```
cd backend
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                 # add GROQ_API_KEY etc.
python -m pytest -q                                  # 153 offline tests, no keys needed
python -m scripts.classify_text --heuristic --examples
python -m scripts.classify_text --examples           # same set through Groq (needs key)
USE_MONGOMOCK=true DEMO_SEED=true SCHEDULER_ENABLED=false uvicorn app.main:app --port 8000
```

API additions: `GET /api/llm/status`; `GET /api/leads?decision=qualified|uncertain|rejected&include_expired=false`; `GET /api/leads/export/all?decision=qualified`; `POST /api/content`; `POST /api/content/{id}/generate`; `POST /api/content/{id}/publish`; `PUT /api/content/{id}/variants/{platform}`; `GET /api/publishing/platforms`; `GET /api/publications`; `POST /api/publications/{id}/complete`.

## 6. Test results (offline: HTTP to Groq, X, Facebook and Google mocked)

```
tests/test_classification.py     40 passed   client vs job-seeker vs other posts; weighting; hard rules
tests/test_recency.py            37 passed   parsing, time zones, relative dates, provenance, all four gates
tests/test_publishing.py         24 passed   X (incl. OAuth1 known-answer vector), Facebook, Google, manual, service
tests/test_collectors.py         24 passed   date provenance per collector, RSS <updated> ignored
tests/test_scoring_api.py        14 passed   Groq SDK calls/errors/repair, deferral on 429, API
tests/test_pipeline.py           14 passed   dedup incl. cross-source URL, undated always rejected
TOTAL                           153 passed
```

Your examples with the heuristic fallback (`scripts.classify_text --heuristic --examples`): **13/13** as expected. All 6 client posts are `qualified` (score 60–67, with the hiring sentence quoted). All 5 job-seeker posts score 0 and are `rejected` (`offering_services` / `seeking_employment`). The project showcase and the learning question score 0. With a 7-day window, a post published 8 days ago is rejected at ingest, even when its search-index date is yesterday.

**Not verified here:** live calls to Groq, X, Facebook and Google. This environment has no keys and cannot reach those hosts, so the tests run the real SDK and HTTP code against recorded-shape responses. Run `scripts.classify_text --examples` with your key and do one dry-run, then one real publish per platform, before relying on them.
