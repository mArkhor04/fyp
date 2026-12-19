# Automated Client Discovery & Voice-Based Interaction System

CT-499 Final Year Design Project · Dept. of CS & IT
Team: Muhammad Ali · Laiba Patel · Azeema Alishah · Daniyal Khan
Supervisor: Muhammad Hammad

This repository holds all work scheduled in the Gantt chart **up to November 2026**:

| Gantt task | Months | Deliverable in this repo | Status |
|---|---|---|---|
| 1 Requirements & Literature Review | Aug–Sep | `docs/01-requirements-specification.md`, `docs/02-literature-review.md`, `docs/04-data-handling-policy.md` | ✅ (interview findings to be filled by the team) |
| 2 System Design | Sep–Oct | `docs/03-system-design.md`, `docs/05-lead-source-compliance.md` | ✅ |
| 3 Lead collection & filter module | Oct–Nov | `backend/app/collectors`, `backend/app/pipeline`, scheduler, audit script | ✅ |
| 4 AI lead scoring & manual verification | Nov–Jan | Phase (i) LLM rubric + heuristic scoring, label API, review dashboard, label export, evaluation script | 🟡 Nov part done; phase (ii) classifier in Dec–Jan |

Progress report: `docs/06-progress-report-nov-2026.md`.

**Dec 2026 update** (Groq LLM, intent-based lead scoring, strict recency, content distribution to X / Facebook / Google / freelance platforms): see `docs/07-groq-scoring-recency-publishing.md` for the problems fixed, configuration and test results.

**Dec 2026 (2)**: Agent-Reach as the primary discovery engine, source picker and time filter in the dashboard, Groq health check and usage statistics, batching/caching, lead deletion. **Why Groq showed no usage, the Agent-Reach platform/credential guide and test results: `docs/08-agent-reach-groq-integration.md`.**

**Dec 2026 (3)**: individual post scoring, LinkedIn posts via the Exa API with your own key, and live progress for collection and scoring runs: `docs/09-post-scoring-linkedin-progress.md`.

**Dec 2026 (4)**: two-stage scoring — a heuristic filter decides which posts are worth sending to Groq (on real LinkedIn posts: −32% tokens, no lost leads): `docs/10-two-stage-scoring.md`.

**Dec 2026 (5)**: Gemini buyer filter before Groq: keyword rules + Gemini (`google-genai`, structured JSON) decide which heuristic-passed posts are real freelance/contract buyers; only those reach Groq. Setup (`GEMINI_API_KEY`), test block and results: `docs/11-gemini-buyer-filter.md`.

**Dec 2026 (6)**: choose the search keywords for each collection run (adapted to every platform's search; sources that cannot search are filtered and say so), and a single final lead score in the list with the full scoring breakdown in the lead details: `docs/12-custom-keywords-final-score.md`.

> **Groq key goes in `backend/.env`, not `.env.example`.** The backend never reads `.env.example`.

## Layout
```
backend/
  app/
    collectors/   hn_algolia, reddit_api, github_api, rss_feed, agent_reach (+ compliance gate)
    pipeline/     normalize, contacts, dedup (SimHash + fuzzy + URL), recency (UTC gate), suppression, ingest
    llm/          Groq API client (official SDK, typed errors, JSON mode)
    scoring/      llm (Groq classifier), assessment (weighted rubric + hard rules), heuristic, service
    content/      Groq copy generation with per-platform limits
    publishing/   x_twitter, facebook, google_indexing, freelance (manual), service
    enrichment/   contact-enrichment agent (Agent-Reach web read, robots.txt)
    api/routes.py REST API · scheduler.py · demo.py · main.py
  config/sources.yaml   which sources run
  scripts/        run_once, audit_leads, eval_scoring, classify_text, facebook_token
  tests/          256 offline tests (pytest + mongomock + respx)
frontend/         React (Vite) review dashboard
docs/             SRS, literature review, design, data policy, compliance register, progress report
docker-compose.yml  MongoDB (the LLM is the hosted Groq API)
```

## Quick start

### 1. Demo mode (no MongoDB, no API keys, no LLM)
```bash
cd backend
pip install -r requirements.txt
USE_MONGOMOCK=true DEMO_SEED=true SCHEDULER_ENABLED=false uvicorn app.main:app --port 8000
# second terminal
cd frontend && npm install && npm run dev      # http://localhost:5173
```
This loads 16 fictional posts: 12 are stored, and the 4 filtered out are a cross-post, an edited repost, a stale post and an undated post. With a Groq key in `backend/.env` they are analysed by Groq; without one the demo (only the demo) scores them with the rule-based heuristic and logs that it did. Windows PowerShell: `$env:USE_MONGOMOCK="true"; $env:DEMO_SEED="true"; $env:SCHEDULER_ENABLED="false"; uvicorn app.main:app --port 8000`

### 2. Real mode
```bash
docker compose up -d                                  # MongoDB on localhost
cd backend && cp .env.example .env                    # put GROQ_API_KEY in .env (+ GROQ_MODEL), optional Reddit/GitHub keys
uvicorn app.main:app --port 8000                      # scheduler collects every 3 h, scores every 30 min
python -m scripts.run_once                            # or: collect + score right now
```
API docs: http://localhost:8000/docs

### 3. Agent-Reach (main collection tool)
The project uses the real **Agent-Reach** tool (github.com/Panniantong/Agent-Reach); it does not re-implement it.
`pip install -r requirements.txt` installs Agent-Reach **v1.6.1 from its GitHub release** into the venv. The PyPI package with the same name is a different project, so don't `pip install agent-reach` on its own.

Check it inside the activated venv:
```powershell
agent-reach web search "need web developer" --limit 2
```
This prints JSON. If it shows `"ok": true`, the tool works on your connection.

How the backend uses it:
| Where | Agent-Reach command | Purpose |
|---|---|---|
| `ar_reddit_hiring` source (**disabled**) | `web search` + `web read` | Reddit blocks the reader, so only search-index dates are available, and those are no longer accepted. Use `reddit_hiring` (official API) |
| `ar_web_dev_partner` source | `web search` + `web read` | Companies, RFPs and nonprofits asking for a development partner |
| `ar_twitter_live` source | `twitter search --backend opencli` | Live X posts using an account connected from the dashboard |
| `ar_linkedin_posts` source | `web search "site:linkedin.com/posts/ …"` | Public LinkedIn posts with a dated activity ID |
| Enrichment agent (runs after every scoring run) | `web read` | Reads a qualified lead's own /contact page for its published email |

Hacker News and GitHub *issues* stay native, because Agent-Reach has no HN channel and its `github search` only searches repositories. The dashboard marks Agent-Reach leads with a purple **Agent-Reach** badge, and **Sources & compliance** shows whether the tool was found.

#### Collect projects from X and LinkedIn

1. Start the API using the Python environment that has Agent-Reach installed. For X sign-in, run it on your desktop and open the dashboard at `http://localhost:5173`.
2. Open **Sources & compliance → Sign in to X**. The first click sets up the Agent-Reach X channel and opens its browser. Sign in on X and finish any verification there. Your X credentials stay in the Agent-Reach browser.
3. In **Lead review → Sources**, click **Re-check**, then **Test** next to **X / Twitter (Agent-Reach live search)**. Select the live source and click **Run collection**. The separate X public search depends on the index and can return no usable posts.
4. In the same picker, select **LinkedIn public posts (Agent-Reach)**. Test it with a 30-day window to allow for indexing delay, then run collection. LinkedIn public posts require no credentials. Agent-Reach's dedicated LinkedIn channel only searches job listings.

Groq scores scoped software projects and outsourced technical contracts. Employment and staffing vacancies score zero. To apply the updated prompt to existing active leads, the API supports `POST /api/score?rescore=true` for up to 500 leads per run.

## Labelling workflow (for the team, Nov–Jan)
1. Enter your name in the top bar → **Lead review** → filter "Needs label".
2. Read the lead, then press **r** (relevant) or **i** (irrelevant). **j/k** move up and down.
3. Aim for 300–500 labels by mid-December, with each member labelling an overlapping 50 so agreement can be measured.
4. `Export labels` → `labels.csv`; `python -m scripts.eval_scoring` → precision/recall/F1/AUC for the LLM and heuristic scorers.
5. Duplicate/stale audit for Objective 1: `python -m scripts.audit_leads --n 200` → fill in `audit_sample.csv` by hand.

## Tests
```bash
cd backend && python -m pytest -q
```
