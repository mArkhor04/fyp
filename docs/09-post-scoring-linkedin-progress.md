# Individual post scoring, LinkedIn discovery and live progress (Dec 2026)

## 1. What changed

| Area | Files |
|---|---|
| Live progress | `backend/app/pipeline/progress.py` (new); `pipeline/ingest.py`, `scoring/service.py` (emit events); `api/routes.py` (tracked scoring runs, `?after=` polling, `/api/runs/active`, the job lock is taken in the request); `main.py` (marks interrupted runs at startup); `frontend/src/RunProgress.jsx` (new); `App.jsx`, `CollectPanel.jsx` |
| Post scoring | `backend/app/scoring/post_score.py` (new); `api/routes.py` (`POST /api/leads/{id}/post-score`); `frontend/src/LeadReview.jsx`, `api.js`, `styles.css` |
| LinkedIn | `backend/app/collectors/exa_search.py` (new); `collectors/__init__.py`, `collectors/catalog.py`, `config.py`, `config/sources.yaml` (new `exa_linkedin_posts` source), `.env.example` (`EXA_API_KEY`) |
| Groq robustness | `llm/errors.py`, `llm/groq_client.py`, `scoring/llm.py`, `scoring/service.py`: handling of "Request too large", explained below |
| Tests | `backend/tests/test_progress_postscore.py` (13 new tests) |

**Database:** no migration is needed. MongoDB stores documents without a fixed schema, so the
new fields are simply added when first written:
- `leads.post_score`;
- `runs.events` and `runs.progress`;
- `kind: "score_job"` run documents.

Existing leads and runs keep working as they are.

**Configuration:** only the optional `EXA_API_KEY` is new (see LinkedIn below).

## 2. Individual post scoring

- **Starting it:** each row has a **Score** button in the new **Post score** column, and the
  detail panel has **Score post** and **Rescore**.
  - The backend sends that one post to Groq with its own short prompt, then validates the answer.
  - The result is stored on the lead as `post_score`, so it is still there when the app is reopened.
- **Factors (100 points):**

  | Factor | Points |
  |---|---|
  | Hiring intent | 25 |
  | Requirement clarity | 15 |
  | Scope and complexity | 15 |
  | Budget / willingness to pay | 15 |
  | Urgency / timeline | 10 |
  | Fit with our services | 20 |

- **Categories:**
  - potential client;
  - job seeker advertising their own skills;
  - general discussion;
  - irrelevant;
  - unclear.

  Only a client can score above 0. "Unclear" is capped at 40. If the quoted hiring sentence is not
  found word for word in the post, the score is capped at 50.
- **Cache:**
  - The stored result is reused, with no Groq call, unless you click **Rescore**, or the post
    text, the model or the prompt changes.
  - The detail panel marks a result as stale when any of those changed.
  - Usage is recorded like every other Groq call, under purpose `post_score`.
- **Separate from the existing system:**
  - Bulk scoring and qualification still produce `lead.score`, with qualified / uncertain /
    rejected and its own rules. Nothing there changed.
  - The UI labels the two clearly: **"Lead score (pipeline qualification)"** and
    **"Individual post score (Groq, this post only)"**, and they appear in separate columns.
  - Post scoring does not take the collection/scoring lock, so it works while a run is in
    progress. Groq calls are still serialised process-wide, so the two never exceed the rate
    limits together.

## 3. LinkedIn

### What the installed Agent-Reach (v1.6.1) can do (verified in its source code)

- The `linkedin` channel has only two actions: **`jobs`** (search job listings) and **`read`**
  (one job listing).
- It has **no post or feed search, with or without a login.**
- Its logged-in mode (`agent-reach login linkedin`) opens a dedicated browser where you sign in
  yourself. Agent-Reach then drives that browser with OpenCLI, relying on LinkedIn's `li_at`
  session cookie.

### Why the logged-in route is not used

1. **It finds job listings, not posts.** Job listings are employment ads, which the qualification
   rules reject anyway, so logging in would not find a single extra project post.
2. **LinkedIn's User Agreement prohibits it.** The agreement forbids scraping and using bots or
   automated software to access the service, logged in or not. Accounts used that way risk
   restriction. Your brief asks to respect LinkedIn's terms, so no LinkedIn login, cookie or
   session is used anywhere.
3. **LinkedIn's official API offers no alternative.** It has no endpoint to search other people's
   posts; the Posts API covers your own or your organization's content.

### What limits the current public route

- Your `ar_linkedin_posts` source (Agent-Reach web search for public `linkedin.com/posts` pages,
  dated by the LinkedIn activity ID) works.
- But Agent-Reach searches through **Exa's free, keyless service**. In testing it allowed about
  one search; then it answered *"You've hit Exa's free MCP rate limit. Create a free Exa account…"*,
  and Agent-Reach paused web search for about an hour.
- Agent-Reach v1.6.1 has no setting for an Exa key, so this limit applies to **every** Agent-Reach
  public source.

### The new route: "LinkedIn posts (Exa API, your key)"

The new `exa_linkedin_posts` source uses Exa's documented Search API with **your own free key**:

- It searches only `linkedin.com/posts` (`includeDomains`).
- It filters by date on Exa's side (`startPublishedDate`).
- It returns up to 100 results per query. The default is 25; Exa bills results above 10.
- It runs 9 queries, one per service area (website, mobile app, custom software, AI agent or
  chatbot, Python automation, Power BI / dashboard, data analysis, MVP, RFPs).
- LinkedIn itself is **not** contacted, and no LinkedIn account is used.
- **Publication dates:** the time decoded from the post's LinkedIn activity ID, which is exact.
  Exa's own date is only used as a pre-filter.
- **Pipeline:** posts go through the same deduplication (including by URL, so a post found by
  both LinkedIn routes is stored once), recency check, rules, Groq scoring and database as every
  other source.

**Setup:**
1. Create a free account at https://dashboard.exa.ai and copy your API key.
2. In `backend/.env`, add `EXA_API_KEY=your-key`. Never put it in `.env.example`.
3. Restart the backend.
4. In **Sources ▾**, "LinkedIn posts (Exa API, your key)" changes from *needs credentials* to
   *ready*. Tick it, click **Test** to try one query, then **Run collection**.

**Limits:**
- Only posts in Exa's index can be found.
- Some posts are indexed late.
- Exa's free credits are limited.
- The key is sent only to `api.exa.ai`, and only in the request header. It never appears in the
  frontend, the logs or the source code.

## 4. Live progress

**How it works:**
- **Run collection** and **Score new** both create a run record and return its ID.
- The code doing the work writes an event at each real step:
  - initialising;
  - loading sources (unusable ones are named, with the reason);
  - connecting to Agent-Reach;
  - each platform's start and finish, with its post count;
  - each platform's processing summary (posts normalised, duplicates removed, rejected by the
    time window, rejected for lacking a trustworthy date, new leads saved);
  - for scoring: unscored leads retrieved, what was filtered without AI (time window, rules,
    cache), each Groq batch (`batch 2/3`, `5/12 analysed`), saving results;
  - errors;
  - a completion summary.
- It also updates a progress counter, including the number of posts the current platform has
  returned so far.
- The panel under the top bar polls `GET /api/runs/{id}?after=<last event>` once per second and
  appends only new events.
- Events belong to their own run record, so messages from different runs can't mix.
- Nothing is estimated on the client:
  - the bar only moves when the backend reports `current/total`;
  - while a stage has no measurable total, the bar shows an indeterminate animation with the
    text "working…".

**Safety:**
- Both buttons are disabled while a run is active.
- The backend refuses a second start with **HTTP 409**; the lock is now taken in the request
  itself, which closes a race the old code had.
- Reloading the page reattaches to the running job (`GET /api/runs/active`).
- If the backend stops mid-run, the run is marked *interrupted* at the next start instead of
  showing "running" forever.

## 5. A Groq problem this testing found, and the fix

- **The problem:** with your model `qwen/qwen3.8-27b`, Groq limits your account to **1,000 output
  tokens per minute**. A batch of 5 posts asks for about 2,000, so Groq refused every batch:
  *"Request too large … OTPM: Limit 1000"*. Retrying can never fix that.
- **The fix:**
  - The client now recognises that error and remembers the model's limit.
  - The scorer splits the batch and scores the posts one at a time.
  - Later batches are sized to fit the limit.
  - The progress log shows a warning when this happens.
  - In the live test, all 10 V2EX posts were then scored; before the fix, all 10 were left
    unscored.
- **Recommendation:** `openai/gpt-oss-120b` allowed about 8,000 tokens per minute on the same key
  and handles batches of 5. Use it for bulk scoring if speed matters. Change it with `GROQ_MODEL`
  in `backend/.env`.

## 6. Test results

**Automated tests** (`python -m pytest -q` in `backend`): **231 passed** (218 existing, 13 new).
The new tests cover:
- progress events matching real execution, including a failing platform;
- scoring progress per batch;
- empty runs;
- Groq authentication errors shown as errors;
- interrupted runs;
- duplicate starts (HTTP 409);
- `after=` polling, with each run's events kept separate;
- the post-score rules;
- the post-score cache, Rescore, and re-scoring when content changes;
- that the pipeline score is left untouched;
- post-score endpoint errors (no key → 400, unknown lead → 404, Groq rate limit → 503);
- the Exa request (domain and date filter, auth header, the 100-result cap);
- activity-ID dates;
- the shared pipeline (URL dedup across both LinkedIn routes, the same recency check);
- "request too large" splitting.

**Live, in a browser, against real Groq and the real Agent-Reach:**
- **Collection run:** V2EX returned 10 posts, all new leads. LinkedIn (Agent-Reach) was reported
  as an error: *Exa rate limit*. Hacker News was reported as an error because this test
  machine's network blocks it. Then scoring ran in the same panel.
- **Duplicate start during a run:** HTTP 409, and both buttons were disabled.
- **Scoring run:** reattached after a page reload, then progressed through batch 1/2 and 2/2.
- **Post scoring** on the Fernway Logistics lead:
  - result: 77/100, *potential client*, with a verified quote and the factor breakdown;
  - Rescore made a new Groq call; a repeat request was served from storage;
  - the same lead kept its pipeline score (*qualified*, 100).
- **Further real Groq checks** with your model: a strong client post 94, a vague client post 37,
  a job seeker 0, a discussion 0.

**Not tested live:** the Exa API route. This needs your `EXA_API_KEY`, and `api.exa.ai` is not
reachable from the test machine. It is covered by the automated tests only.
