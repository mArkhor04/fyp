# Custom collection keywords and the single final lead score (Dec 2026)

![Keywords, final score in the list, scoring breakdown](screenshots/keywords-and-final-score.png)

## 1. Choosing keywords

The collection panel now has a **Search keywords** field below the source picker and the time
window. Those two controls are unchanged; the keywords work alongside them.

- **Adding:** type a keyword and press Enter (or `,`, or the Add button). Several can be added at
  once, separated by commas. Up to 10 keywords per run, each 2–100 characters.
- **Removing:** use the × on a keyword. Backspace in the empty field moves the last keyword back
  into the field.
- **Changing:** click a keyword to move it back into the field and edit it.
- **Validation:** empty entries and duplicates are refused with a message. Duplicates are
  detected ignoring case and spacing, so "Shopify store" equals "SHOPIFY   store". The backend
  applies the same checks and answers HTTP 400.
- **Defaults:** come from `default_keywords:` in `backend/config/sources.yaml`, which lists the
  topics of the built-in queries. Use **Reset to defaults** to restore them.
- **Reuse:** the next visit starts with the previous run's keywords. **Recent** lists earlier
  keywords; click one to add it, or use × to remove it from the history.
- **No keywords:** **Clear all** runs every source with its built-in queries, exactly as before.
- **Visibility:**
  - The line under the keywords says what the next collection will use.
  - **How the selected sources use these keywords** lists, for each selected source, whether it
    *searches* with them, can only *filter*, or uses its built-in queries. It shows the exact
    queries that will be sent and any limitation.
  - Each run's progress header and result box show the keywords it used.

## 2. How keywords reach the search

```
dashboard keywords -> POST /api/pipeline/run {sources, window, keywords}
  -> validate_keywords (400 on empty / duplicate / too long / too many)
  -> run_collection(keywords=...) -> collector.keywords
  -> collector.search_queries(): keywords in the platform's query format
       (the source's built-in `queries` are NOT used for that run)
  -> Agent-Reach CLI / platform API
```

Code: `backend/app/collectors/keywords.py`, which holds the rules for every route below.

A bare topic such as "Shopify store" is wrapped in buyer phrasing, so the search finds people
asking for the work rather than articles about the topic. A keyword that already expresses a
request ("looking for a Power BI consultant") is used as typed. Engines that require *every* word
to match get only the keyword's main terms ("Power BI consultant").

| Source | Keywords | Query sent for "Shopify store" |
|---|---|---|
| Agent-Reach web search (Exa) | **search** | `client looking for a freelancer or agency for Shopify store - paid project` |
| Agent-Reach LinkedIn posts | **search** | `site:linkedin.com/posts/ looking for a freelancer or agency for Shopify store in published posts since <window start>` |
| Agent-Reach X public search | **search** | `looking for a freelancer or agency for Shopify store` (Agent-Reach adds `site:x.com OR site:twitter.com`) |
| Agent-Reach X live (your account) | **search** | `"Shopify store" ("looking for" OR hiring OR "need someone") since:<date>` |
| Agent-Reach Reddit / Facebook public | **search** | `[Hiring] Shopify store` / `looking for a freelancer or agency for Shopify store` |
| Exa API (LinkedIn posts) | **search** | `looking for a freelancer or agency for Shopify store` |
| Hacker News | **search** | Algolia `query=Shopify store` inside the latest hiring threads |
| GitHub issues | **search** | `Shopify store label:bounty is:issue is:open` and `Shopify store "looking for" is:issue is:open` |
| Reddit (official API) | **search** | `/r/<sub>/search?q=Shopify store&restrict_sr=1&sort=new` |
| Agent-Reach V2EX board | **filter only** | none: the board is read, and only posts containing the keyword are kept |
| RSS feed | **filter only** | none: the feed is read, and only entries containing the keyword are kept |

Each collected post records the keyword that found it (`extra.keyword`, or
`extra.keywords_matched` for filtered sources). The detail panel shows it as **Found by**. Each
run stores `keywords` and a per-source `keyword_plan` (mode, the exact queries, limitations) for
review in the collection history.

### Platform limitations

These are checked against the installed Agent-Reach v1.6.1 and are shown in the dashboard.

- **V2EX:** Agent-Reach's V2EX channel has no search action, only `hot`, `node`, `read` and
  `user`. Keywords can only filter the latest posts of the outsourcing board. Posts are mostly in
  Chinese, so use Chinese keywords there (for example 小程序, "mini-program"). Text without spaces
  is matched as a substring.
- **RSS:** a feed is a fixed list, so keywords can only filter it.
- **Reddit / Facebook public search:** only search-index dates are available, so the recency
  filter rejects those results whatever the keyword. Use the official Reddit API source for dated
  Reddit posts.
- **X public search:** Exa often returns few usable X posts.
- **Hacker News:** Algolia requires every word, so short keywords work best.
- **GitHub:** 2 searches per keyword. The limit is 10 searches/minute without `GITHUB_TOKEN`.
- **LinkedIn:** the Agent-Reach `linkedin` channel itself is blocked by policy (it needs a
  logged-in browser). LinkedIn posts are found through Exa's index with `site:` scoping, and
  LinkedIn is never contacted.

### Verified live

The real Agent-Reach LinkedIn source was run from this session with:

- "Shopify store", which returned 10 dated LinkedIn posts, for example "WE'RE HIRING | FREELANCE
  SHOPIFY DEVELOPER" and "Need Shopify E-Commerce Store Developer?";
- then "Power BI dashboard" + "mobile app MVP", which returned 20 posts, for example "Looking for
  a Power BI Expert" and "CONTRACT OPPORTUNITY | POWER BI DEVELOPER".

The calls carried the keyword queries and none of the built-in ones.

A V2EX run with 小程序 kept the one board post that mentions it. That run found a bug: whole-word
matching never matched inside Chinese text. It is fixed and covered by a test.

## 3. The final lead score

There is still exactly **one** stored score: `lead.score`. It is written by the scoring pipeline at
the stage that decided the post:

- **Groq** for posts that reached it;
- otherwise the heuristic filter, the Gemini-stage keyword rules, Gemini, or the recency check;
- the rule-based scorer when Groq is not configured.

`backend/app/scoring/final.py` derives what the dashboard shows from it. This summary is computed
for each response and never stored, so it cannot get out of sync. It contains:

- `value`: 0–100;
- `decision`;
- `source`: who decided;
- `classification`: potential client, job seeker, employment ad, general discussion, irrelevant
  or unclear;
- `explanation`.

`GET /api/leads` and `GET /api/leads/{id}` both return it as `final`.

**Leads list:** shows only the final score. It is coloured by the decision: green for qualified,
amber for uncertain, red for rejected. A lead without one shows **Not scored**, plus "awaiting
AI" when it passed the heuristic filter and waits for Groq. Sorting ("Highest final score",
heuristic, newest, recently collected) and all filters are unchanged.

**Detail panel, Scoring section:**
- The final score is the headline, with its decision, classification, who decided and the
  explanation.
- Below it, a breakdown with:
  - the final overall score;
  - the heuristic score and threshold;
  - whether the post passed the threshold;
  - the Gemini buyer filter;
  - whether it was sent to Groq, and why not;
  - the Groq AI score;
  - the AI classification, and whether Groq, Gemini or rules produced it;
  - intent and category;
  - the individual post score;
  - the keyword or query that found the post.
- Stages that did not run show a status ("Not analysed by Groq", "Not reached — stopped by the
  heuristic filter", …) instead of an empty or misleading number.
- Collapsible sections hold the Groq (or rule-based) scoring factors, the heuristic reasons and
  the Gemini details.
- The individual post score box stays at the bottom. **Score post** updates that row in place.

![Breakdown of a post stopped by the heuristic filter](screenshots/score-breakdown-filtered.png)

Nothing in the scoring pipeline changed: heuristic screening, the Gemini buyer filter, Groq, bulk
"Score new" and individual post scoring all work as before.

## 4. Database and configuration

No migration is needed. The new collection and indexes are created at startup.

- **`keyword_history`:** a new collection with one document per keyword (use count, last use).
  It has a unique index on the normalised keyword.
- **`app_settings`:** the document `collection_keywords` holds the previous run's list.
- **Run documents:** gain `keywords`. Their `collect` part gains `keyword_plan`.
- **Collected posts:** gain `extra.keyword` or `extra.keywords_matched`.
- **`config/sources.yaml`:** gains `default_keywords:`. Edit it to change the dashboard defaults.
- **New API endpoints:**
  - `GET /api/collection/keywords`
  - `POST /api/collection/keywords/plan`
  - `DELETE /api/collection/keywords/history?keyword=`
- **`POST /api/pipeline/run`:** accepts `keywords`. Leaving it out keeps the old behaviour, which
  the scheduler also uses.

## 5. Tests

`backend/tests/test_keywords_final_score.py` has 21 tests covering:

- validation;
- every platform's query format;
- the plan;
- for the collectors below, that the keywords really reach each discovery call: Agent-Reach
  LinkedIn (and that built-in queries are used without keywords), V2EX and RSS filtering, and
  Exa, GitHub, HN and Reddit;
- run records and history;
- API validation;
- the final summary for every stage;
- that list and detail return the same final score, and that it is never stored.

A browser end-to-end run checked:

- adding one keyword, then several;
- the duplicate and empty-keyword errors;
- removing and changing keywords;
- the plan preview;
- a real Agent-Reach LinkedIn collection with automatic bulk scoring;
- the final-score-only list;
- three different leads' breakdowns;
- **Score post** updating the panel.

Groq was replaced by a local stand-in for that run, because this environment has no Groq key.
The full suite has 306 tests and all pass.
