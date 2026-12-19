# Gemini buyer filter: keyword rules + Gemini, before Groq (Dec 2026)

## 1. Where it sits

The heuristic screening from `docs/10-two-stage-scoring.md` is unchanged and still runs first, as a
separate measure. The new stage sits between it and Groq:

```
collect -> normalize -> de-duplicate -> recency check
  -> heuristic screening (no API)                 ai_status "filtered" when it fails
  -> Groq cache check (already analysed: reuse)
  -> GEMINI BUYER FILTER
       a) keyword rules (no API)                   ai_status "prefilter_rejected"
       b) Gemini cache (same post text: reuse)
       c) Gemini classification (google-genai)     ai_status "gemini_rejected" when not qualified
  -> Groq (only posts Gemini marked is_qualified_lead = true)
  -> final score
```

Code: `backend/app/scoring/gemini_filter.py` (rules, schema, client) and `_gemini_stage` in
`backend/app/scoring/service.py` (pipeline hook).

## 2. Stage a: keyword rules

The rules are `passes_prefilter(post_text)` and `prefilter_reason(post_text)`. The keyword lists are
at the top of `gemini_filter.py` so they can be edited:

- `SELLER_PHRASES`: "open to work", "opentowork", "available for hire", "available for projects",
  "looking for my next role", "dm me if you need", "check out my portfolio". If any of these
  appears, the post is rejected.
- `BUYER_SIGNALS`: "looking for", "hiring", "need a", "seeking", "in search of", "budget", "rfp",
  "quote", "contractors", "freelancers", "agency". A post passes only if it contains at least one
  of these **and** is longer than `MIN_POST_CHARS` (40) characters.

All matching is case-insensitive. Seller phrases match whole words only. On a real LinkedIn buyer
post, plain substring matching read "open to **work**ing with an early-stage founder" as "open to
work" and rejected a genuine client. Buyer signals are still matched as substrings on purpose:
"need a" should also match "need an app", and "quote" should match "quotes".

## 3. Stage c: Gemini classification

| | |
|---|---|
| SDK | `google-genai` (official; **not** the deprecated `google-generativeai`) |
| Model | `GEMINI_MODEL`, default `gemini-2.5-flash` |
| Config | `system_instruction` = the qualification prompt, `response_mime_type="application/json"`, `response_schema`, `temperature=0.1` |
| Output | validated with the Pydantic model `LeadClassification` |

The response schema pins the field order, so Gemini writes its reasoning before it decides:

1. `reasoning`
2. `poster_role` (buyer / seller / other)
3. `engagement_type` (freelance_project / contract_role / full_time_job / none)
4. `service_needed`
5. `contact_method`
6. `confidence_score` (0–1)
7. `is_qualified_lead`

### Reliability

- **429 / 500 / 503 / 504** are retried with exponential backoff: `GEMINI_BACKOFF_SECONDS × 2^n`,
  plus jitter, capped at 60 s. When Google sends a `retryDelay`, that delay is used instead.
  Up to `GEMINI_MAX_RETRIES` retries.
- **An invalid JSON answer** is retried once.
- **`classify()` never raises.** When a post still fails, it returns a fallback with
  `is_qualified_lead: false`, so one bad post never crashes a batch.
- **A failed post is deferred in the pipeline, not rejected.** It stays `pending` and is retried on
  the next run. A temporary quota problem therefore never throws away a lead.
- **If a whole chunk of requests fails** (an outage, or the daily quota is used up), the stage
  stops. The remaining posts are left pending instead of each one waiting through its backoff.
- **Concurrency**: at most `GEMINI_MAX_WORKERS` (5) requests in flight. `GEMINI_MIN_INTERVAL_SECONDS`
  adds spacing; for example, 6 keeps you under a 10-requests-per-minute free-tier quota.
- **Caching**: answers are cached in `gemini_cache`, keyed by prompt version + model + post text.
  The same post is never classified twice.
- **No key** (or `GEMINI_ENABLED=false`): the stage is skipped with a warning in the run progress,
  and posts go straight to Groq as before.

## 4. Setup

1. Create a key at https://aistudio.google.com/apikey.
2. In `backend/.env` (never in `.env.example`, which is only a template):

   ```
   GEMINI_API_KEY=your-key
   GEMINI_MODEL=gemini-2.5-flash
   ```

3. Install the SDK with `pip install -r requirements.txt`.
4. Check the key with the three sample posts:

   ```
   python -m app.scoring.gemini_filter
   ```

   This prints, for each sample, the keyword-rule result and Gemini's JSON. The samples are a
   genuine freelance buyer, a freelancer pitching themselves, and a full-time job post. Gemini is
   called for all three, even those the rules reject, so the API and schema are verified.
5. Alternatively, open the dashboard: **Groq usage → Gemini buyer filter → Test Gemini**. This
   makes one real request.

The API key is never returned by the API, logged, or stored in `llm_usage`.
`GET /api/llm/gemini/status` reports only whether a key is set.

## 5. Dashboard

- **Lead review, pipeline stage filter**: "Rejected by Gemini-stage keyword rules", "Rejected by
  Gemini (not a buyer)", and "Qualified by Gemini (sent to Groq)".
- **AI column**: "rules ✕" and "Gemini ✕". Hover to see the reason.
- **Lead detail**: a *Gemini buyer filter* box showing role, engagement type, confidence, service
  needed, contact method and Gemini's reasoning, or the keyword rule that rejected the post.
- **Individual post score**: skipped for posts rejected at the Gemini stage, unless you use
  "Score anyway".
- **Groq usage tab**:
  - Gemini requests, tokens (including thinking tokens), latency and 429s;
  - posts rejected by the rules, and Gemini's qualified / not-qualified / cached / failed counts.
  - Gemini calls are kept out of the Groq figures, and out of `GROQ_DAILY_TOKEN_BUDGET`.

![Gemini rejected a full-time job](screenshots/gemini-rejected-detail.png)
![Gemini usage](screenshots/gemini-usage-panel.png)

## 6. Tests and measurements

`backend/tests/test_gemini_filter.py` has 29 tests. They use the real `google-genai` SDK with only
its HTTP traffic mocked. They check:

- the request body: system instruction, temperature 0.1, JSON mime type, schema enums, nullable
  fields and field order;
- 429 backoff, including `retryDelay`;
- the fallback on persistent failure or invalid JSON;
- that 400 is not retried;
- order and the concurrency cap in `classify_many`;
- that the key never appears in results or usage;
- that rule-rejected and Gemini-rejected posts never reach Groq;
- that the heuristic still filters on its own;
- cache reuse, deferral on failure, the outage stop, and the no-key skip;
- the usage split, the API stage filters and the post-score gate.

The keyword rules were also run on the 114 real LinkedIn posts from `docs/10`, using Groq's earlier
answers as ground truth.

- 87 posts pass the heuristic gate.
- The keyword rules reject 1 of those 87.
- That one *was* a buyer by Groq's judgement. It says "In search **for** a reliable development team",
  and the list only has "in search of". Add "in search for" to `BUYER_SIGNALS` if you want it.
- Before the whole-word fix for seller phrases, the rules rejected 3 of 84 buyer posts.

Gemini's own accuracy on real posts has not been measured yet, because it needs a Gemini key. Run
`python -m app.scoring.gemini_filter`, then a scoring run, and compare the "Qualified by Gemini"
filter with Groq's decisions.
