# 03 — System Design

**Gantt task:** Task 2, System Design (Sep–Oct 2026)
**Version:** 1.0 · November 2026

## 1. Architecture overview

```mermaid
flowchart LR
  subgraph Sources["Permitted lead sources"]
    HN[HN Algolia API]
    RD[Reddit OAuth API]
    GH[GitHub REST API]
    RSS[Tender / RFP RSS]
    AR[Agent-Reach CLI\nweb + github only]
  end

  subgraph Backend["FastAPI backend (pilot laptop)"]
    SCH[APScheduler]
    COL[Collectors]
    PIPE[Pipeline\nnormalise → recency → suppression\n→ exact dedup → near dedup]
    SCO[Scoring service\nrecency gate → Groq classifier → rule validation\nheuristic fallback → supervised model (phase ii)]
    ENR[Enrichment agent\nAgent-Reach web read + robots.txt]
    OUT[Outreach module\nSMTP / IMAP / tracking]:::later
    CONV[Conversation agent\ntext → WebRTC voice]:::later
    REQ[Requirement extraction\n+ Google Calendar]:::later
    API[REST API]
  end

  DB[(MongoDB)]
  OLL[Groq API\nGROQ_MODEL from .env]
  UI[React dashboard]

  SCH --> COL --> PIPE --> DB
  HN & RD & GH & RSS & AR --> COL
  SCH --> SCO --> DB
  SCO --> OLL
  ENR --> AR
  ENR --> DB
  API <--> DB
  UI <--> API
  OUT --> DB
  CONV --> OLL
  CONV --> REQ --> DB

  classDef later stroke-dasharray: 5 5,opacity:0.7
```

Dashed boxes are designed here and built in later Gantt tasks (5–7).

**Style.** A modular monolith: one FastAPI process with clear module boundaries (`collectors`, `pipeline`, `scoring`, `enrichment`, and later `outreach`, `conversation`, `extraction`). This fits one-laptop deployment (constraint C1) better than microservices. Modules talk through MongoDB documents, not direct calls, so a module can later be moved into its own worker (e.g. the voice agent).

## 2. Technology choices
| Concern | Choice | Reason |
|---|---|---|
| API | FastAPI | Async-capable, typed (Pydantic), automatic OpenAPI docs at `/docs` |
| Storage | MongoDB Community + PyMongo | Lead documents are semi-structured and vary by source; TTL indexes for retention |
| Scheduling | APScheduler (in-process) | No broker needed. Can move to Celery beat if work must be spread over several machines |
| LLM | Groq API via the official `groq` SDK; model from `GROQ_MODEL` (default `openai/gpt-oss-120b`) | Hosted, fast, JSON mode; model swappable without code changes |
| Agent web access | Agent-Reach CLI (subprocess) | Uniform JSON, backend fallback; wrapped by a policy gate |
| Fuzzy matching | rapidfuzz | Fast C++ string similarity for near-duplicate confirmation |
| Frontend | React + Vite | Proposal stack; fast dev server with an API proxy |
| Tests | pytest, mongomock, respx | Collectors and pipeline tested offline with mocked HTTP and DB |

## 3. Data model (MongoDB)

### 3.1 `leads`
| Field | Type | Notes |
|---|---|---|
| `_id` | ObjectId | |
| `fingerprint` | string | SHA-256 of normalised title+text. **Unique index** |
| `source`, `source_id` | string | **Unique compound index**; source name from sources.yaml |
| `canonical_url` | string | https, no www, tracking params removed |
| `title`, `text` | string | text capped at 20k chars |
| `author`, `company` | string? | company guessed from HN "Company \| Role \| …" convention |
| `posted_at`, `collected_at`, `last_seen_at` | datetime (UTC) | |
| `seen_count`, `also_seen_in[]` | int, [string] | merged re-sightings (cross-posts, reposts) |
| `keywords[]` | [string] | web, mobile, react, python, ai_ml, budget, freelance, … |
| `remote` | bool? | |
| `contact` | {emails[], websites[], channel_note} | **published** contact only |
| `status` | enum | new → scored → qualified / rejected; suppressed; contacted |
| `score` | {value 0–1, backend, rationale, features, scored_at} | primary score |
| `baseline_score` | same shape | heuristic, always stored for comparison |
| `label` | {value bool, reviewer, note, labelled_at}? | manual verification |
| `extra` | object | source-specific data, `simhash` (int64), `undated`, `thread_kind`, … |

Indexes: `uniq_fingerprint`, `uniq_source_item`, `canonical_url`, `posted_at`, `(status, score.value)`, `label.value`.

### 3.2 Other collections
| Collection | Purpose | Retention |
|---|---|---|
| `raw_items` | Every collector item as fetched, for audit | **TTL 30 days** |
| `runs` | Collect/score run reports with per-source counts and errors | indefinite (small) |
| `suppression` | `{key: sha256(email or domain), kind, reason, created_at}` | indefinite (required to honour opt-out) |
| `labels_audit` | Every label decision with the previous value | project duration |
| *(Task 5)* `messages` | Outbound/inbound emails, tracking events | 12 months |
| *(Task 6)* `conversations` | Turns, consent flag, hand-off events | transcripts deleted 90 days after extraction unless the client consents to longer |
| *(Task 7)* `requirements`, `meetings` | Structured briefs, calendar event ids | project duration |

### 3.3 Lead status state machine
```mermaid
stateDiagram-v2
  [*] --> new: collected
  new --> scored: score < threshold
  new --> qualified: score ≥ threshold
  scored --> qualified: label = relevant
  qualified --> rejected: label = irrelevant
  scored --> rejected: label = irrelevant
  rejected --> qualified: label = relevant
  qualified --> contacted: email sent (Task 5)
  new --> suppressed: opt-out
  scored --> suppressed: opt-out
  qualified --> suppressed: opt-out
  contacted --> suppressed: opt-out
```
A manual label always takes precedence over the model score (`status_after_score`).

## 4. Module design

### 4.1 Collectors (`app/collectors/`)
An abstract `Collector(name, options, settings)` defines `collect() -> Iterable[RawItem]`. `KINDS` maps a YAML `kind` to its class. Adding a source means writing one class and one YAML entry.

| Kind | Endpoint | Selection logic |
|---|---|---|
| `hn_algolia` | `/search_by_date?tags=story,author_whoishiring` then `tags=comment,story_<id>` | top-level comments only; in the freelancer thread only "SEEKING FREELANCER" comments |
| `reddit_api` | OAuth client-credentials → `oauth.reddit.com/r/<sub>/new` | title `[Hiring]` or "hiring" flair; drop `[For Hire]`, removed and deleted posts |
| `github_issues` | `/search/issues?q=… created:>=since` | issues only (PRs dropped) |
| `rss` | any feed URL | optional include-regex on title+summary |
| `agent_reach` | `agent-reach <channel> <action> <query> --limit N` | policy-gated; only page-published dates accepted (search-index dates never) |

### 4.2 Pipeline (`app/pipeline/ingest.py`)
For each item, in order (the cheapest check first):

1. **Same item seen before** → update `last_seen_at`; count `dup_same_item`.
2. **Recency** (`app/pipeline/recency.py`, same for every source): the original publication date, normalised to UTC, must be within `RECENCY_DAYS`. Older → `stale`; missing / invalid / ambiguous / untrusted provenance (`search_index`, `updated`, `retrieved`) → `undated`; future → `future_dated`. Imprecise dates (naive times, date-only, "3 days ago", "yesterday") take the *earliest* instant they could mean. There is no `allow_undated` option.
3. **Minimum length** (40 chars) → `too_short`.
4. **Extract contacts** → **suppression check** → `suppressed` (never stored).
5. **Exact fingerprint** match → merge sighting → `dup_exact`.
6. **Near duplicate:** SimHash Hamming ≤ 3 → duplicate. ≤ 18 → candidate, confirmed if rapidfuzz `token_set_ratio ≥ 90` and length ratio ≥ 0.7. Or same author with title similarity ≥ 92 → merge → `dup_near`.
7. Insert the `Lead` and add it to the in-memory near-duplicate index.

The near-duplicate index is loaded once per run from the last 2 × `RECENCY_DAYS` days of leads. A linear scan is fine up to roughly 10⁵ leads. Beyond that, band the 64-bit hash into 4 × 16-bit blocks (Manku et al., 2007).

### 4.3 Agent-Reach integration and compliance gate
```mermaid
sequenceDiagram
  participant S as Scheduler / Enrichment agent
  participant G as check_policy()
  participant C as AgentReachClient
  participant A as agent-reach CLI
  S->>G: (channel, action)
  alt channel in BLOCKED or unknown, or action not allowed
    G-->>S: PolicyViolation (no process spawned)
  else allowed (web, github)
    G-->>C: ok
    C->>A: subprocess agent-reach web search "<query>" --limit N
    A-->>C: JSON envelope {ok, items, error}
    C-->>S: items or CollectorError(code)
  end
```
* `ALLOWED_CHANNELS = {github: search/read, web: search/read}`
* `BLOCKED_CHANNELS = {linkedin, twitter, facebook, instagram, reddit, xiaohongshu, boss}`, with reasons. These are **hard-coded**: editing sources.yaml cannot enable them.

**Enrichment agent.** For qualified leads that have a website but no email, it reads `/contact`, `/contact-us`, `/about` and `/` (at most 3 pages), checking robots.txt before each page. It keeps only addresses on the company's own domain and never guesses address patterns.

### 4.4 Scoring (`app/scoring/`)
```mermaid
sequenceDiagram
  participant J as score job
  participant O as Groq API
  participant H as Heuristic
  participant DB as MongoDB
  J->>O: GET /api/tags (model present?)
  loop each unscored lead
    alt LLM available
      J->>O: POST /api/chat (rubric prompt, format=json, temperature 0)
      O-->>J: {"score":0-100, "is_client_lead", ..., "rationale"}
    else error / unavailable
      J->>H: features → logistic score
    end
    J->>H: baseline score (always)
    J->>DB: $set score, baseline_score, status
  end
```
* **Rubric.** Points for being a hiring post (30), service match (20), contract/freelance acceptable (15), remote (10), clear scope (10), budget or timeline (10), and a contact channel (5). Job-seeker posts are capped at 5; on-site full-time-only roles at 35.
* **Heuristic.** A weighted logistic model over 11 interpretable features. Its weights are hand-set now and will be re-fitted on labels in phase (ii).
* **Threshold.** `QUALIFY_THRESHOLD` defaults to 0.6. It will be tuned on the labelled set to meet P and R ≥ 0.75.
* **Phase (ii) design (Dec–Jan).** Features are `all-MiniLM-L6-v2` embeddings (384-d) of title+text plus metadata (source one-hot, remote, has_email, keyword flags). Candidate models are LogisticRegression, LinearSVC and GradientBoosting. Evaluation is a stratified 80/20 split with 5-fold CV on train. The best model is stored as `score` with backend `classifier:<version>`. The LLM and heuristic scores are kept for comparison.

### 4.5 REST API (current)
| Method & path | Purpose |
|---|---|
| `GET /api/health` | liveness |
| `GET /api/stats` | counts by status/source, labels, suppressed, last runs |
| `GET /api/leads?status&source&q&labelled&min_score&sort&page&page_size` | paginated list (no full text) |
| `GET /api/leads/{id}` | full lead |
| `POST /api/leads/{id}/label` `{relevant, reviewer, note}` | verify; returns new status |
| `DELETE /api/leads/{id}/label` | clear label |
| `POST /api/collect` | start a collection run (409 if a job is running) |
| `POST /api/score?rescore=` | start a scoring run |
| `GET /api/runs` | run history |
| `GET /api/sources` | sources + Agent-Reach policy |
| `POST /api/suppression` `{value, reason}` | opt-out/deletion: hash-suppress + purge |
| `GET /api/labels/export?fmt=csv\|json` | training/evaluation export |

Interactive OpenAPI docs are served at `http://localhost:8000/docs`.

### 4.6 Planned modules (interfaces fixed now)
* **Outreach (Task 5).** `POST /api/outreach/draft/{lead_id}` → LLM draft. A human edits and approves. `POST /api/outreach/send/{id}` → SMTP (Gmail app password, ≤ 400/day, 1 per 30 s). `GET /t/o/{token}.gif` is the open pixel; `GET /t/c/{token}` is the click redirect; an IMAP poller matches `In-Reply-To` headers. `GET /u/{token}` is the one-click opt-out → suppression.
* **Conversation (Task 6).** `POST /api/conv/{token}/message` for text. A WebRTC session (aiortc) streams audio: VAD → faster-whisper (small/int8) → `llama3.2:3b`, streamed → Piper, sentence by sentence. Hand-off events are written to `conversations` and shown in the dashboard.
* **Extraction & calendar (Task 7).** LLM → `{scope, platform, timeline, budget_range, constraints, open_questions}` stored in `requirements`. Google Calendar `events.insert` with OAuth installed-app flow.

## 5. Deployment
```mermaid
flowchart LR
  B[Browser: reviewer] -- https --> CF[Cloudflare Tunnel]
  L[Lead's browser: voice link] -- https/WebRTC --> CF
  CF --> FE[Vite build served by FastAPI / nginx]
  CF --> BE[uvicorn :8000]
  BE --> M[(mongod :27017)]
  BE --> O[api.groq.com]
  BE --> AR[agent-reach CLI]
```
Everything runs on the pilot laptop. `docker-compose.yml` starts MongoDB; the LLM is the hosted Groq API. Before the tunnel is opened (pilot), dashboard authentication (FR-DB-7) must be in place, and the `/api/*` admin routes must stay off the public tunnel hostname.

## 6. Security & privacy design
* Secrets live only in `.env` (git-ignored). Agent-Reach keys are set with `agent-reach configure` in the user's own terminal, never in code.
* The suppression list stores SHA-256 hashes only. Raw data has a 30-day TTL. Deletion purges leads.
* No credential-based scraping: every blocked channel is enforced in code.
* Descriptive User-Agent, per-source rate limits, robots.txt checked by the enrichment agent.
* CORS is limited to the dashboard origin.

## 7. Traceability (requirements → modules → tests)
| Requirement | Module | Test |
|---|---|---|
| FR-LC-3/4 | collectors/*, agent_reach.check_policy | test_collectors.py::test_policy_*, test_agent_reach_* |
| FR-LC-6/7 | pipeline/ingest, dedup | test_pipeline.py::test_ingest_filters, test_rerun_* |
| FR-LC-8, NFR-8 | pipeline/suppression | test_suppressed_contact_is_never_stored, test_purge_* |
| FR-SC-2/3 | scoring/llm, service | test_scoring_api.py::test_llm_scorer_and_fallback |
| FR-SC-4/5/6 | api/routes | test_api_list_label_export_suppress |
| NFR-1 | scripts/audit_leads.py | manual audit sheet |
| NFR-2 | scripts/eval_scoring.py | — (needs labels) |
