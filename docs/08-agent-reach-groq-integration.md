# Agent-Reach discovery, Groq verification, time filters, source selection and lead management (Dec 2026)

Everything below was checked against **Agent-Reach v1.6.1** (the version pinned in
`backend/requirements.txt`): its source code (`agent_reach/channels/*.py`,
`runtime/public_web.py`, `runtime/manage.py`, `transcribe.py`), its own commands
(`agent-reach channels`, `agent-reach doctor`), and live calls made on 2026-12-12.
Groq was checked with real API requests using your key.

## 1. Why the Groq dashboard showed no usage

**Groq was never called.** Two things combined:

1. **The key was in the wrong file.** `app/config.py` loads only `backend/.env`
   (`env_file=BACKEND_DIR / ".env"`, an absolute path, so the working directory does
   not matter) plus real environment variables. `backend/.env.example` is a template
   and is never read, so `GROQ_API_KEY` was empty.
2. **The code fell back to the heuristic without telling you.** The old default
   `SCORING_BACKEND=auto` meant "use Groq if a key is set, otherwise the rule-based
   heuristic". With no key it scored every lead with the heuristic. It logged nothing
   and showed nothing in the UI, so the app looked like it worked.

There was no cache hiding calls, no leftover Ollama code path, and no API errors being
swallowed. Nothing was sent to Groq at all.

**What changed so this cannot happen silently again**

- The default is now `SCORING_BACKEND=llm`. Without a key, scoring **refuses to run**
  and says why: the "Score new" button returns HTTP 400, and a pipeline run reports
  "Groq analysis did not run".
- `auto` still exists, but it logs a WARNING and records the reason on the run and on
  every lead it scores.
- On startup, the backend warns when `backend/.env` is missing, when the key is empty,
  or when **`.env.example` contains a real-looking key**.
- The *Groq usage* tab shows the same warnings.
- **Test Groq connection** makes one real request. It reports model, HTTP status,
  latency, tokens and remaining quota, and returns a clear error for a bad key, a bad
  model, a rate limit, a timeout or exhausted quota. The key itself is never returned
  or logged.

### What you need to do

```bash
cd backend
cp .env.example .env
```

Then, in `backend/.env`:

```env
GROQ_API_KEY=gsk_...your key...
GROQ_MODEL=openai/gpt-oss-120b
```

Then:

1. **Remove the key from `backend/.env.example`.** Leave `GROQ_API_KEY=` empty there;
   that file is committed to git. `backend/.env` is git-ignored.
2. If the key was ever pushed in `.env.example`, **revoke it** at
   console.groq.com/keys and create a new one.
3. Restart the backend.
4. Open *Groq usage* and click **Test Groq connection (real request)**.

**Verified here:** a real request with your key succeeded. Model `openai/gpt-oss-120b`,
HTTP 200, 281–718 ms. With `GROQ_REASONING_EFFORT=low`, the same request used 106 input
and 23 output tokens, against 89 output tokens without it. Groq's response headers
showed a limit of **1,000 requests/day** and about **8,000 tokens/minute** for this
key's tier. `llama-3.3-70b-versatile` returned HTTP 404 (retired by Groq).

## 2. Agent-Reach: what it is, what it needs, what it can do for leads

### Does Agent-Reach need an LLM?

**No.** Agent-Reach is a CLI that fetches data and prints JSON. Its dependencies are
`requests`, `loguru`, `pyyaml` and `yt-dlp`, with no model library. Search uses Exa's
hosted search (`mcp.exa.ai`, no key) and page reading uses Jina Reader (`r.jina.ai`,
no key).

The **only** place it uses an AI model is **audio transcription**:

- `youtube transcribe` and `xiaoyuzhou transcribe` call Whisper on Groq
  (`whisper-large-v3`) or OpenAI;
- the key is set with `agent-reach configure groq-key`.

This app does not use transcription, so **no LLM, and no Ollama, is needed for
Agent-Reach**. All AI analysis stays in this app's Groq integration. Ollama has been
removed from the project.

### Channels in the installed Agent-Reach, and how this app uses them

| Channel | Requires | How this app uses it | Publication date |
|---|---|---|---|
| `web` (search + read) | nothing | **Lead source** `ar_web_dev_partner`: Exa search, then Jina reads each page | Only Jina's "Published Time", read from the page itself, is accepted. Exa's result date and Exa's fallback reader are not. In live tests most pages had no date, so most results are rejected. |
| `v2ex` (`node`, `read`, `hot`) | nothing (public V2EX API; about 120 requests/hour per IP) | **Lead source** `ar_v2ex_outsourcing`: the `outsourcing` board | API `created` time: **trusted**. Works well. Posts are mostly Chinese, and Groq classifies them correctly. |
| `twitter` (`search`) | Public search needs no credentials. Live search uses the Agent-Reach X session opened from the dashboard. | `ar_twitter_public` (Exa index) and `ar_twitter_live` (OpenCLI) | Creation time decoded from the post ID. The tested public query returned no usable results. |
| `reddit` (`search`, `read`, `subreddit`) | `--backend public-web`: nothing. `opencli`: `agent-reach login reddit` | **Lead source** `ar_reddit_public`, **public-web only**, off by default | Search-index dates only, so **rejected**. Reddit blocks the page reader. For dated Reddit posts use **`reddit_hiring` (official API)**. |
| `facebook` (`search`, `profile`) | `--backend public-web`: nothing. `opencli`: `agent-reach login facebook` | **Lead source** `ar_facebook_public`, **public-web only**, off by default | Search-index dates only, so **rejected** |
| LinkedIn public posts | No credentials | `ar_linkedin_posts`: Agent-Reach `web search` scoped to LinkedIn posts | Accepts post activity IDs for publication time. The dedicated LinkedIn job channel is disabled. |
| `instagram` | `agent-reach login instagram` (browser) | Blocked | Browser-session automation; its search finds users, not posts |
| `xiaohongshu`, `boss` | browser login | Blocked | Browser-session automation; not a client market (Boss is a job-seeker platform) |
| `github` (`search`, `read`) | nothing (`agent-reach configure github-token` optional) | Not used | `github search` finds repositories, not hiring posts. The native `github_paid_issues` source searches issues. |
| `youtube`, `bilibili`, `xueqiu`, `xiaoyuzhou` | none / browser login / Groq key (transcription) | Not used | Videos, stocks and podcasts, not hiring posts |

"Blocked" is enforced in code (`app/collectors/agent_reach.py`). The gate checks the
channel, the action **and the backend**. Reddit and Facebook use `--backend public-web`.
X supports both public-web and an explicit OpenCLI source. LinkedIn posts use a
domain-scoped Exa query through Agent-Reach without fetching LinkedIn pages.

### Platforms Agent-Reach does not cover with real dates

- **Reddit:** the official Data API (`reddit_hiring` source). You need
  `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` from a free "script" app at
  reddit.com/prefs/apps.
- **X / Facebook (official APIs):** reading posts at scale through the X API is a paid
  tier, and Facebook does not offer search across public posts. Neither is implemented
  for lead discovery.
- **Hacker News:** Agent-Reach has no HN channel, so the native `hn_whoishiring` (HN
  Algolia API) stays.
- **GitHub issues:** native `github_paid_issues`.

### Installation and setup (your machine)

```bash
cd backend
pip install -r requirements.txt   # already done; installs Agent-Reach v1.6.1 from GitHub
agent-reach channels              # JSON list of channels (proves the CLI runs)
agent-reach doctor                # status of every channel, no network
agent-reach web search "need a developer to build our website" --limit 3
agent-reach v2ex node outsourcing --limit 3
agent-reach reddit search "[Hiring] developer" --limit 3 --backend public-web
```

- For X live search, open **Sources & compliance → Sign in to X**. Complete sign-in
  in Agent-Reach's browser, then re-check the source picker and test X live search.
  LinkedIn public posts and X public search require no sign-in.
- Optional: if Exa or Jina are blocked on your network, run
  `agent-reach configure proxy http://host:port`.
- Agent-Reach keeps its own settings in `~/.agent-reach/config.yaml`.
- The backend finds the executable on `PATH`, or next to the venv's Python. Set
  `AGENT_REACH_BIN` to a full path if it lives elsewhere.

### How to test each source independently

- **In the dashboard:** open *Sources ▾* and click **Test** next to a source. It runs
  one small query and shows how many results came back and what the date check
  decided for each. Nothing is stored and Groq is not called.
- **API:** `POST /api/lead-sources/{id}/test?window=7d`
- **Status of every source:** `GET /api/lead-sources`. The statuses are:
  - `ready`
  - `needs_credentials` (the response names the variable)
  - `needs_setup`
  - `not_installed`
  - `unsupported` (the installed Agent-Reach lacks that channel or action)
  - `blocked` (policy)

  Unusable sources are greyed out in the dropdown, and a run that includes one reports
  why, per source.

**Live results here (window 30 days):**

| Source | Result |
|---|---|
| V2EX | 5 of 5 results inside the window |
| Web | 5 results, all without a trusted date |
| Reddit / Facebook public routes | 5 results each, all without a trusted date |
| X public route | no usable content |
| Reddit API | correctly refused: `needs_credentials` |
| Example RSS feed | correctly refused: `needs_setup` |
| Hacker News, GitHub | not reachable from this cloud container (DNS / proxy); they work on a normal network |

## 3. Pipeline: source selection, time window, analysis

1. The dashboard offers sources from `GET /api/lead-sources`. That list is built from
   the installed Agent-Reach (`channels` + `doctor`), `config/sources.yaml` and the
   policy; the frontend has no list of its own.
2. **Run collection** sends `POST /api/pipeline/run {"sources": [...], "window": "24h"}`.
   A custom range sends `{"start": "...Z", "end": "...Z"}` instead. The backend
   validates both: unknown sources and invalid ranges get HTTP 400.
3. Only the selected sources run. Each collector is given the window, and every item
   goes through the same recency check:
   - the original publication time, in UTC, from a trusted source;
   - imprecise dates count as the oldest time they could mean;
   - missing, untrusted, future and out-of-window dates are rejected.
4. Deduplication: same item, same URL across sources, exact text, near-duplicate
   (SimHash), and previously deleted posts.
5. Before Groq:
   - the recency check runs again (each lead keeps the window it was collected under);
   - the rule pre-filter removes explicit job seekers and English posts with neither
     hiring language nor a technical topic (other languages always go to Groq);
   - the result cache is checked.
6. **Groq** classifies the rest, **5 posts per request**. The code then validates every
   answer:
   - the weighted score is recomputed;
   - job seekers, non-hiring and non-technical posts are set to 0;
   - the hiring quote must appear word for word in the post;
   - ambiguous or tentative intent becomes `uncertain`;
   - the model cannot override recency.
7. Results are stored, and the list shows leads published in the selected window. The
   window is applied again in the database query on every request.

**Groq efficiency (measured on the same 13 example posts):**

| Mode | Requests | Tokens | Time | Correct |
|---|---|---|---|---|
| One post per request | 13 | 13,673 | 62.6 s* | 13/13 |
| Batches of 5 | 3 | 4,771 | 6.2 s | 13/13 |

\* Mostly waiting for the per-minute token limit to reset.

So `GROQ_BATCH_SIZE=5` is the default. Caveat: batched scores within the qualified band
were more uniform (87 for every client post, against 75–79 when scored one at a time).
Set `GROQ_BATCH_SIZE=1` if you prefer finer score differences over a third of the cost.

**Rate limits:**

- The SDK retries 429, 5xx and network errors up to `GROQ_MAX_RETRIES` times, with
  exponential backoff and Groq's `retry-after`.
- Calls are serialised (`GROQ_MAX_CONCURRENCY`).
- When Groq's `x-ratelimit-remaining-*` headers run low, the next call waits for the
  reset.
- If Groq is still limited, the run **pauses**: the remaining leads are marked
  "deferred" and analysed on the next run, never downgraded silently.
- `GROQ_DAILY_TOKEN_BUDGET` sets a hard daily cap.

**Usage monitoring:** every Groq call is stored in `llm_usage` with:

- tokens (input, output, cached, reasoning);
- latency and HTTP status;
- error type;
- Groq's rate-limit headers.

No prompt text and no key are stored. The *Groq usage* tab, backed by
`GET /api/llm/usage`, shows requests, tokens, failures, rate limits, average latency,
leads analysed, leads served from cache, and leads rejected before Groq (by reason).

## 4. Lead deletion

- **One lead:** the 🗑 icon on each row, or *Delete* in the detail panel. It asks for
  confirmation, then calls `DELETE /api/leads/{id}`.
  - It deletes the lead and its label history, and drops the cached classification.
  - It keeps a tombstone (IDs and a content hash only) so the same post is **not
    collected again**.
- **All leads:** *Delete all leads* shows a warning, then asks you to type `DELETE`.
  It then calls `DELETE /api/leads?confirm=DELETE_ALL_LEADS`; without that exact token
  the backend refuses.
  - It deletes all leads, label history, collected raw posts and cached
    classifications.
  - It **keeps** the suppression list, run history, Groq usage, content and
    publications.
  - It is refused while a collection is running.
- No migration is needed. New collections (`deleted_leads`, `llm_cache`, `llm_usage`)
  and their indexes are created automatically at startup.

## 5. Status of each requirement

**Implemented and tested (offline tests + live runs in this session)**

- Agent-Reach as the discovery engine (`web`, `v2ex`, `twitter`, `reddit` and
  `facebook` public routes), normalised into the existing pipeline.
- Source dropdown built from the backend, with Select all / Clear all. Only the
  selected sources are queried, and the choice is saved in the browser.
- A per-source live test.
- Time filter (8 presets + custom range), enforced by the backend at collection,
  before Groq, at display and at export.
- Recency fixes, including:
  - search-index dates are never used;
  - the Jina-vs-Exa reader distinction (previously, an Exa fallback date was trusted);
  - X post IDs decoded to their exact creation time.
- Groq: real health check, usage tracking, typed errors, no silent fallback,
  diagnostics for the `.env` mistake.
- Pre-filter, cache and batching, with measured savings.
- Single and bulk deletion (database-backed, with confirmation).
- Lead qualification on real Groq:
  - your 13 examples: 13/13;
  - the Chinese V2EX client post qualified, and a Chinese seller post rejected;
  - a prompt-injection post rejected;
  - a hedged post marked `uncertain` with score 0.

**Implemented, waiting for your credentials or configuration**

- `reddit_hiring` (Reddit official API): needs `REDDIT_CLIENT_ID` and
  `REDDIT_CLIENT_SECRET`.
- RSS tender feeds: need a real feed URL in `config/sources.yaml`.
- Groq on your machine: put the key in `backend/.env`, as described above.

**Not possible because of platform restrictions or policy**

- Logged-in browser routes in Agent-Reach (Reddit, Facebook, Instagram, LinkedIn,
  Xiaohongshu, Boss): blocked by the project's compliance policy.
- LinkedIn's dedicated job-listing channel is disabled. The public-post source searches the Exa index.
- Reddit and Facebook through public search: technically work, but carry no
  trustworthy publication date, so the strict recency rule rejects them. This is
  expected, not a fault.
- X through public search: Agent-Reach currently returns no usable results.

**Manual steps for you**

1. Move the Groq key from `.env.example` to `backend/.env`, blank it in
   `.env.example`, and revoke it if it was ever pushed.
2. Restart the backend (`uvicorn app.main:app --port 8000`) and the frontend
   (`npm run dev`), then run **Test Groq connection**.
3. Optional: create the Reddit API app and add its keys.

## 6. Running and testing

```bash
cd backend
uvicorn app.main:app --port 8000           # backend
python -m pytest -q                        # 210 offline tests (no keys, no network)
python -m scripts.classify_text --examples # your examples through real Groq (needs the key in .env)
```

```bash
cd frontend
npm run dev                                # http://localhost:5173
```

Offline test results (`python -m pytest -q`): **210 passed**. The 57 tests added in this
round are in `tests/test_pipeline_api.py` (51) and in `tests/test_classification.py`
(the tentative-intent and ambiguity tests).
