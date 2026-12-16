# Two-stage lead scoring: heuristics first, Groq only for promising posts (Dec 2026)

## 1. Why irrelevant LinkedIn posts reached Groq

The only thing between collection and Groq was a narrow pre-filter (`heuristic.prefilter_reason`).
It rejected a post only in three cases:
- it carried an explicit `[For Hire]` / `SEEKING WORK` label;
- it contained decisive self-promotion;
- it had **neither** hiring words **nor any technical topic**.

Almost every LinkedIn post mentions AI, software or development, so nearly all of them passed.
On 114 real LinkedIn posts collected on 2026-12-16, the old pipeline sent **112 (98%)** to Groq.

The existing heuristic scorer did weigh hiring intent, but it was computed only *after* Groq, as a
comparison score. It never gated anything.

The indexed LinkedIn text also contained the **author's profile headline**, for example "Helping
businesses scale with AI" or "Open to fresher roles & internships". That text is not the post, so it
misled both the rules and Groq, and it cost tokens.

## 2. The new pipeline

```
collect -> normalize (LinkedIn: post body only, headline kept as metadata)
        -> de-duplicate -> recency check
        -> STAGE 1: heuristic screening (every post, no API call)
               score 0-100 + preliminary class + reasons, stored on the lead
               passed = score >= threshold AND class is "potential client" or "unclear"
        -> save every post (passed: ai_status "pending"; filtered: ai_status "filtered")

Score new / pipeline scoring
        -> retrieve unscored posts + filtered posts that now clear a LOWERED threshold
        -> recency check -> heuristic gate (re-screened if the rules or threshold changed)
        -> cache check (same post text + same analysis settings -> earlier Groq answer, no call)
        -> STAGE 2: Groq (only eligible posts; trimmed text; 5 per request; adaptive to limits)
        -> deterministic validation -> save (ai_status "analyzed")
```

**Stage 1** is `heuristic.screen()`, in the same module as the existing heuristic scorer, and it reuses
that module's patterns. It adds:
- **Weaker request phrasings**, so differently worded requests still pass: "can anyone recommend…",
  "we need a website", "planning to build…", "quotes for…", "need help building…", "looking for a
  tech partner…".
- **Contextual negatives:**
  - sellers phrased as buyers: "I can help with…", "opening my calendar", "taking on new clients",
    "looking for companies with an AI project";
  - partner, white-label and reseller calls;
  - employee job ads: apply now, notice period, full-time, salary;
  - announcements and engagement posts: "here are 5 lessons", "excited to share", "what do you think?";
  - `#OpenToWork`;
  - non-technical requests.
- **Platform rules:**
  - LinkedIn: `#hiring` together with freelance or project terms;
  - V2EX: `项目外包`/`预算` is a client, `接单`/`承接` is a seller.
- **Non-English posts:** the English patterns cannot judge them, so they are passed to Groq unless a
  platform rule recognizes them.

**Scoring (points add up, then clamped to 0–100):**

| Signal | Points |
|---|---|
| Hiring phrase | +45 |
| Hiring label | +30 |
| Weaker request phrase | +25 |
| Technical topic, with a request | +15 |
| Technical topic, without a request | +5 |
| Budget | +8 |
| Timeline | +5 |
| Business context | +5 |
| Project-based work | +5 |
| Scope details | +4 |
| Seller | −45 |
| Partner / white-label call | −55 |
| Job seeker | −60 |
| Employee job ad | −30 |
| Discussion | −25 |
| Explicit self-label (`[For Hire]`) | −80 |

Because topic keywords alone are worth only +5, a post full of technical words without a request
cannot pass.

**Preliminary classes:**
- potential client;
- unclear;
- job seeker (including freelancers and agencies selling);
- employment ad;
- discussion;
- irrelevant.

**Stage 2 (Groq)** is unchanged in what it decides: intent, potential client or not, project type,
scope, urgency, budget, the score, and an explanation. It still applies all the earlier rules,
including the verified hiring quote and recency. It now receives only posts that passed, with links
and hashtag blocks removed.

**Separate scores:**
- `lead.heuristic.score`: stage 1;
- `lead.score`: the AI lead score from Groq qualification, stage 2;
- `lead.post_score`: the individual post score.

Filtered posts get a `lead.score` record from the `heuristic-filter` backend that says so, and are
never shown as AI scores.

**Individual post scoring** follows the same gate. For a filtered post it answers *"skipped"* with the
reason. **Score anyway** (`force=true`) sends it deliberately.

## 3. The threshold

- **Default: 35** (`HEURISTIC_MIN_SCORE` in `backend/.env`).
  - A clear hiring phrase plus a technical topic gives about 60.
  - A weaker request such as "can anyone recommend an agency… we need a website" gives about 40–45.
  - Topic-only posts get 5 and sellers 0, so 35 lets differently worded requests through while
    stopping posts without any request.
- **Changing it without editing code:** *Groq usage* tab → **AI filter threshold**. The slider shows,
  before you save, how many stored posts would pass at the new value. **Save threshold** stores it in
  the database and **Reset to default** returns to `.env`. API: `GET/PUT /api/settings/heuristic`.
- **What changes when you save:**
  - New collections use the new value.
  - After **lowering** it, the next **Score new** also picks up earlier-filtered posts that now
    clear it.
  - After **raising** it, posts already analyzed keep their Groq results; nothing is re-sent.
- `PREFILTER_ENABLED=false` turns the gate off, sending every post to Groq.

## 4. What you can see in the dashboard

**Columns:**
- **Heuristic:** the score, ✓ passed or ✕ filtered, and the class;
- **AI score:** shown only if Groq analyzed the post; otherwise "not sent", "awaiting AI" or "expired";
- **Post score.**

**Detail panel:**
- **Heuristic screening (stage 1, no AI):** score against the threshold, passed or filtered, class,
  whether it was sent to Groq, the explanation, and each signal with its points;
- **AI lead score (Groq, stage 2);**
- **Individual post score.**

**Filter "Pipeline stage":**
- passed the heuristic filter;
- rejected by heuristics;
- sent to Groq;
- awaiting AI analysis;
- potential clients;
- job seekers / irrelevant.

**Sort:** highest heuristic score.

**Progress messages:**
- **Collection:** collecting, then per platform: normalized and duplicates removed, then *heuristic
  scoring: X passed the threshold, Y filtered; all saved*, then a summary with the totals.
- **Scoring:** retrieving posts to process; the heuristic gate (evaluated, eligible, filtered);
  *skipped N already analyzed (cache)*; how many will be sent and how text is trimmed and batched;
  each Groq batch; processing and saving; a summary (evaluated, filtered, eligible, scored by Groq,
  requests, from cache, failed).

**Groq usage cards:** heuristic stage (evaluated, filtered, eligible) and sent to Groq (cached
skipped, failed).

## 5. Measured on real LinkedIn posts

RESULTS_PLACEHOLDER

## 6. Tests

`python -m pytest -q` in `backend`: **255 passed** (24 new in `tests/test_two_stage.py`). They cover:
- genuine requests passing, including different wordings;
- sellers, partner calls, job ads, discussions, `#OpenToWork` and irrelevant posts being filtered;
- topic keywords alone not scoring high;
- the threshold;
- non-English and V2EX rules;
- LinkedIn headline removal;
- screening at collection;
- filtered posts never reaching Groq while being kept for review;
- a lowered threshold re-opening filtered posts;
- the cache and identical posts costing no new requests;
- the post-score gate and its override;
- the stage filters;
- the heuristic sort;
- the threshold API.

## 7. Limitations

- The rules are English plus a few V2EX Chinese tags. Other languages are always passed to Groq.
- A heuristic filter can still drop a real lead written very unusually. Section 5 shows how many of
  Groq's positives it kept on real data. Review the *Rejected by heuristics* filter occasionally, and
  lower the threshold if you see leads there.
- Filtered posts are re-checked only when the threshold is lowered or the rules change. Re-analyzing
  a single filtered post with Groq needs **Score anyway**.
