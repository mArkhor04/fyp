# 05 — Lead-Source Compliance Register

A source may be set `enabled: true` in `backend/config/sources.yaml` only after it appears here with **Terms checked** filled in (team member's initials and date). Re-check every source before the pilot, because terms change.

## 1. Approved / candidate sources
| Source | Access method | Documented API? | Auth | Rate limit we respect | Lead quality notes | Status | Terms checked |
|---|---|---|---|---|---|---|---|
| Hacker News "Who is hiring?" + "Freelancer? Seeking freelancer?" | Algolia HN Search API `hn.algolia.com/api/v1` | Yes | None | ≤ 1 req/s (we make ~3–6 per run) | High intent; many full-time roles (heuristic penalises them); the freelancer thread is very relevant | Enabled | ☐ ___ / ___ |
| Reddit r/forhire, r/hiring, r/jobbit, r/freelance_forhire | Official Data API, OAuth client-credentials (free script app) | Yes | Client id/secret | Free tier is 100 queries/min per client; we use ~4 per run with a 1 s delay | Many small projects; noisy; `[For Hire]` posts dropped | Enabled (needs keys) | ☐ ___ / ___ |
| GitHub issues (paid help / bounties) | REST `GET /search/issues` | Yes | Optional token | 10 search req/min unauthenticated, 30 with token | Low volume, precise (bounty labels) | Enabled | ☐ ___ / ___ |
| Agent-Reach `web search` (Exa index): companies / RFPs | `agent-reach web search` (source `ar_web_dev_partner`) | Exa's hosted endpoint, used by Agent-Reach | None by default | ≤ 5 queries × 15 results per run; on `RATE_LIMITED` the query is skipped | Company "looking for agency" pages, RFP pages; often undated | **Enabled (main collector)** | ☐ ___ / ___ |
| Reddit public `[Hiring]` posts via Agent-Reach `web search` + `web read` | Exa index finds posts; Jina Reader fetches the public post page (source `ar_reddit_hiring`) | Not Reddit's own API: public pages through third-party search/reader services, **no login, no session** | None | ≤ 6 queries + ≤ 40 page reads per 3-hour run | Many small projects; `[For Hire]` filtered out; undated posts rejected | **Disabled (Dec 2026)**: Reddit blocks the reader, so these results only carry the search index's date, which is not accepted as a publication date. Use the official-API collector (`reddit_hiring`) | ☐ ___ / ___ |
| Agent-Reach `web read` (Jina Reader) | `agent-reach web read <url>` | Jina Reader public endpoint | None | ≤ 3 pages per lead; robots.txt checked | Enrichment only (published contact pages) | Used by enrichment agent | ☐ ___ / ___ |
| Agent-Reach `github search/read` | `agent-reach github …` | GitHub API through gh CLI / REST | Optional | As GitHub | Same data as the native GitHub collector | Allowed, not configured | ☐ ___ / ___ |
| Public tender / RFP portals (RSS) | `rss` collector | Feed published for subscribers | None | 1 fetch per run | Formal projects; check eligibility (often local-firm only) | Template only (`example_rfp_feed`) | ☐ ___ / ___ |

## 2. Rejected sources
| Source | Reason |
|---|---|
| Agent-Reach `linkedin jobs` | Job listings are excluded. Public LinkedIn posts use the Agent-Reach web search index. |
| Upwork, Fiverr | Out of scope in the proposal; terms prohibit automated access |
| Agent-Reach `reddit` channel | Runs through a logged-in browser session (OpenCLI). Public posts are reached via the `web` channel instead (no login); the official OAuth collector remains as an alternative |
| Agent-Reach `facebook`, `instagram` browser routes | Browser-session collection is disabled |
| Agent-Reach `xiaohongshu`, `boss`, `bilibili`, `v2ex`, `xueqiu`, `youtube`, `xiaoyuzhou` | Not relevant to the target market and/or login-based. Not reviewed, so blocked by default |

## 3. Agent-Reach channel assessment (v1.6.x)
Based on the project README ("Supported Platforms" and "Security" sections) and the channel source code:

| Channel | Level (upstream) | Mechanism | Our decision |
|---|---|---|---|
| github | default | `gh api` → public REST API fallback | ✅ allowed (search, read). Note: `search` covers repositories only, so issue leads use the native collector |
| web | default | Exa search; Jina Reader → Exa read | ✅ allowed (search, read) |
| reddit | optional | OpenCLI in Agent-Reach's own browser with an imported reddit login | ⛔ blocked. Public posts are reached through `web search`/`web read` (the route the channel itself lists as `public_web`) |
| linkedin | optional | Job-listing search and read | Disabled. Public posts use `web search`. |
| twitter | experimental | Public index or browser search | Public index enabled. Live search requires the user to connect their account. |
| facebook / instagram | experimental | Browser login | Browser routes disabled |
| others | default/optional | Mixed | ⛔ blocked until reviewed |

**Enforcement:** `backend/app/collectors/agent_reach.py` → `check_policy()` raises `PolicyViolation` before any process is spawned. It is covered by tests `test_policy_blocks_login_based_channels`, `test_agent_reach_client_never_spawns_for_blocked_channel` and `test_agent_reach_collector_config_cannot_enable_linkedin`.

**Operational rules**
* Install Agent-Reach **from GitHub**, not PyPI (the README warns that the PyPI package of the same name is a different project).
* Use **Sources & compliance → Sign in to X** to opt in to the X browser route on the local desktop. Agent-Reach manages the session.
* Keep the Exa/Jina free usage within their limits. On `RATE_LIMITED`, the run records the error and continues.


## Content distribution platforms (added Dec 2026)

| Platform | Integration | Official? | Automated? | Notes |
|---|---|---|---|---|
| X (Twitter) | X API v2 `POST /2/tweets`, `POST /2/media/upload` | Yes | Yes (when enabled, `PUBLISH_DRY_RUN=false`) | User-context token required; access tier/credits set by X |
| Facebook Page | Graph API `/{page-id}/feed`, `/{page-id}/photos` | Yes | Yes | Page token with `pages_manage_posts`, `pages_read_engagement`; App Review for non-admin use |
| Google | Indexing API (JobPosting / BroadcastEvent pages only); Search Console API (sitemaps, URL Inspection) | Yes | Partly | Ordinary pages: the indexing request itself is manual (Search Console has no API for it) |
| Upwork | none used | n/a | **No, manual** | API needs approved key for a stated use; no profile/catalog publishing API; unapproved automation risks bans |
| Fiverr | none used | n/a | **No, manual** | No public API for gigs |
| Freelancer.com | none used | n/a | **No, manual** | Official API exists (approved apps), but bid/message endpoints would be automated outreach; out of scope |

The publishing integrations use the APIs and manual steps listed above.


## Agent-Reach routes (updated 2026-12-12, Agent-Reach v1.6.1)

| Source id | Agent-Reach command | Contacts the platform? | Login / browser | Status |
|---|---|---|---|---|
| `ar_web_dev_partner` | `web search` + `web read` | Exa (search), Jina Reader (reads the result page) | none | Enabled |
| `ar_v2ex_outsourcing` | `v2ex node outsourcing` | V2EX public JSON API | none | Enabled |
| `ar_twitter_public` | `twitter search --backend public-web` | Exa index only | none | Enabled; often empty |
| `ar_twitter_live` | `twitter search --backend opencli` | X website through Agent-Reach | User signs in through the local dashboard | Manual selection |
| `ar_linkedin_posts` | `web search` scoped to LinkedIn posts | Exa index only | none | Enabled |
| `ar_reddit_public` | `reddit search --backend public-web` | No: Exa index only | none (opencli backend blocked) | Off by default: index dates only -> rejected |
| `ar_facebook_public` | `facebook search --backend public-web` | No: Exa index only | none (opencli backend blocked) | Off by default: index dates only -> rejected |
| linkedin, instagram, xiaohongshu, boss | — | — | browser session | **Blocked in code** |

The old `ar_reddit_hiring` (web search filtered to reddit URLs) is replaced by `ar_reddit_public`. The gate in `app/collectors/agent_reach.py` checks channel, action **and backend**.
