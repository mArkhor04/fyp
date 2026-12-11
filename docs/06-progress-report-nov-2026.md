# 06 — Progress Report (up to November 2026)

**Project:** Automated client discovery & voice-based interaction system for project acquisition
**Reporting period:** August – November 2026 · **Date:** November 2026

## 1. Status against the Gantt chart
| Task | Planned | Status | Evidence |
|---|---|---|---|
| 1 Requirements & Literature Review | Aug–Sep | **Complete**, except recording the interview findings | SRS (doc 01) with 40+ numbered requirements and an interview guide; literature & tool review (doc 02); data-handling policy (doc 04) |
| 2 System Design | Sep–Oct | **Complete** | Architecture, data model, state machine, sequence diagrams, API, deployment, traceability (doc 03); source compliance register (doc 05) |
| 3 Lead collection & filter module | Oct–Nov | **Complete (code); live audit pending** | 5 collector types incl. Agent-Reach adapter; 7-step filter pipeline; scheduler; run reports; audit script; 30 passing tests |
| 4 AI lead scoring & manual verification | Nov–Jan | **On track**: phase (i) done | Ollama rubric scorer + heuristic baseline with automatic fallback; label API with audit trail; React review dashboard with keyboard labelling; label export; evaluation script |
| 5–10 | Jan–Jun | Not started (as planned) | Interfaces for outreach, conversation and extraction fixed in doc 03 §4.6 |

## 2. Work completed

### 2.1 Lead collection (Task 3)
* **Sources:** Hacker News hiring and freelancer threads (Algolia API), Reddit hiring subreddits (official OAuth API), GitHub paid/bounty issues (REST), generic RSS for tender portals, and **Agent-Reach** (`web`/`github` channels).
* **Agent-Reach integration.** It is used both as a collector and as the tool of a contact-enrichment agent. Reviewing its README and code showed that several channels (Reddit, LinkedIn, X, Facebook, Instagram) work by re-using a logged-in browser session. That conflicts with our proposal's constraint to use only documented APIs, and LinkedIn is explicitly out of scope. We therefore added a **code-level compliance gate**: only `web` and `github` are allowed, and the other channels are refused before any process starts. Reddit uses the official API instead. The adapter was checked against the real Agent-Reach v1.6.1 CLI (argument format, JSON envelope, error handling).
* **Filtering pipeline:** same-item → recency (30 days) → minimum length → published-contact extraction (including obfuscated "name [at] domain [dot] com") → hashed suppression list → exact fingerprint → near-duplicate (64-bit SimHash, with candidates confirmed by fuzzy match) → store. Duplicates are merged as re-sightings (`seen_count`, `also_seen_in`), so cross-posting is visible.
* **Robustness:** one failing source does not stop the others. Each run stores per-source counts and errors, which the dashboard shows.

### 2.2 Scoring and verification (Task 4, phase i)
* **Rubric prompt** (7 weighted criteria, hard caps for job-seeker posts and on-site full-time roles) sent to a local Ollama model with JSON output at temperature 0.
* **Heuristic baseline** (11 interpretable features, logistic). It is always stored next to the LLM score, so the two can be compared later.
* A **manual label** overrides the model status, and every label change is audited.
* **Dashboard:** filter, search, sort, detail view with score rationale and published contact, keyboard labelling (j/k/r/i), run overview, source and compliance view, opt-out/deletion form.

### 2.3 Verification performed
* **30 automated tests pass** (collectors with mocked HTTP, pipeline, compliance gate, scoring fallback, API).
* **Bugs found by the tests and fixed:**
  * the GitHub collector would have let pull requests through (an empty `pull_request` object is falsy);
  * an edited repost ("Still looking! …") slipped past SimHash-only near-duplicate detection (Hamming distance 9). Fixed by adding a candidate band with fuzzy-match confirmation.
* **Demo-data run (fictional posts):** of 15 items, 11 were stored and 4 correctly filtered (1 cross-post, 1 edited repost, 1 stale, 1 undated). Heuristic scoring ranked all client posts above the job-seeker and on-site full-time posts.
* The dashboard was checked in a headless browser: all three views render, labelling works, and there are no console errors.

> **Not yet measured:** the live metrics (duplicate/stale rate on ≥ 200 real leads; LLM precision/recall). These need the system running against live sources with keys, and the team's labels. My development sandbox had no access to those sites.

## 3. Plan for December – January
1. Register the Reddit script app and a GitHub token; run the scheduler continuously from 1 December.
2. Each member labels about 100 leads, with 50 overlapping, to compute Cohen's κ.
3. Run `audit_leads.py` once ≥ 200 leads exist and complete the manual audit sheet → report against the < 5 % target.
4. Phase (ii): sentence-transformer + metadata features → scikit-learn classifiers; compare with the LLM and heuristic on a held-out 20 %; tune the threshold for P and R ≥ 0.75.
5. Benchmark Qwen2.5 7B against Llama 3.1 8B on the labelled set, recording latency per lead on CPU and GPU.
6. Start Task 5 (outreach) in January: Gmail SMTP and IMAP, tracking pixel and redirect, opt-out route.

## 4. Risks and mitigations
| Risk | Impact | Mitigation |
|---|---|---|
| Low volume of relevant leads from the free sources | Too few positive labels | Add the HN freelancer thread history (`months_back: 3`); add vetted RFP feeds; use Agent-Reach `web search` queries |
| HN posts are mostly full-time roles | Class imbalance | Report per-source metrics; use stratified splits; the freelancer thread is weighted higher |
| Exa/Jina free endpoints rate-limited or changed | Agent-Reach collector unavailable | It is optional; errors are logged and the other sources continue |
| LLM too slow on CPU laptops | Scoring backlog | Use `qwen2.5:3b`; score only new leads; the heuristic fallback is automatic |
| Platform terms change | Compliance | Re-check the register (doc 05) before the pilot |

## 5. Items the team must complete
* Fill in the interview findings (doc 01 §6.3) from real conversations with freelancers and agencies.
* Initial and date the **Terms checked** column in doc 05.
* Check every reference in doc 02 against the original source.
