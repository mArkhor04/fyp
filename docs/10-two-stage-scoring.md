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

114 real public LinkedIn posts were collected through Agent-Reach on 2026-12-16 with five searches,
including the noisier ones from your `ar_linkedin_posts` source. Both runs used the same model
(`openai/gpt-oss-120b`) and batch size (5), with no cache.

| | Before (old pipeline) | After (two-stage) | Change |
|---|---:|---:|---:|
| Posts sent to Groq | 112 of 114 | 88 of 114 | −21% |
| Groq requests | 25 | 18 | −28% |
| Input tokens | 62,324 | 40,049 | −36% |
| Total tokens | 80,361 | 54,910 | **−32%** |
| Time | 562 s | 344 s | −39% |
| Groq-positive posts (qualified + uncertain) | 85 | 83 | |
| **Groq-positive posts dropped by the heuristic filter** | | **0** | |

Input tokens fell more than the number of posts because the LinkedIn author headline and links are no
longer sent.

**The two posts that differ were sent to Groq in both runs;** Groq judged them differently on the
cleaner text:
- *"Looking for Agency & Sales Partners for AI / IT Projects"* is in fact a seller looking for people
  who bring it projects on commission. Groq now rejects it, which is more accurate.
- *"Can anyone recommend a good freelance agent builder?"* is a referral on someone else's behalf.
  It changed from `uncertain` to `rejected`.

**Threshold sweep** on the same posts, judged against Groq's verdicts:

| Threshold | Pass the filter | Groq-positive posts lost | Sent but rejected by Groq |
|---|---:|---:|---:|
| 25–35 | 88 | 0 | 3 |
| 40 | 87 | 1 | 3 |
| 45 | 86 | 1 | 2 |
| 50 | 83 | 3 | 1 |

35 is the highest threshold that loses no lead.

**What the filter removed** (the 17 filtered among the 99 stored posts):
- agency launch announcements ("Introducing Aigency…", "I'm launching an AI Automation Agency!",
  "I quit my job to start an AI automation agency");
- vendor posts ("We build AI agents and automations for businesses…", "Your business doesn't need
  more software…");
- founder updates;
- white-label reseller offers;
- service advertisements ("currently taking on new projects").

**In the real UI (browser), on the same posts:**
- **First "Score new":** 99 evaluated by heuristics; 17 filtered; 82 eligible; 82 scored by Groq in
  17 requests (50,189 tokens); 0 failed.
- **Second "Score new":** 0 posts to process and **0 new requests**.
- **"Score anyway" on a filtered agency announcement:** Groq agreed (0/100, general discussion).

**Caveat:** these searches were aimed at hiring posts, so most results were genuine leads. With broader
or noisier queries the filter removes a larger share and saves correspondingly more.

**Earlier pattern fixes.** The first version of the filter dropped 7 of Groq's 85 positives. Each miss
was examined and fixed:
- "looking for someone who can work with me" had been read as a job hunt;
- a "Channel Partner CRM" product name had triggered the partner penalty;
- long phrases such as "looking for a custom AI agent making agency" had not matched;
- "AI Agent Builders" and "Expert Wanted" had not been recognized;
- white-label wording in a *buyer's* post had been penalized.

## 6. Tests

`python -m pytest -q` in `backend`: **256 passed** (25 new in `tests/test_two_stage.py`). They cover:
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
