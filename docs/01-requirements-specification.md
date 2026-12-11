# 01 — Software Requirements Specification (SRS)

**Project:** Automated client discovery & voice-based interaction system for project acquisition
**Course:** CT-499 Final Year Design Project · Dept. of CS & IT
**Team:** Muhammad Ali (DT-23019), Laiba Patel (DT-23028), Azeema Alishah (DT-23029), Daniyal Khan (DT-23046)
**Supervisor:** Muhammad Hammad, Lecturer CSIT
**Gantt task:** Task 1, Requirements & Literature Review (Aug–Sep 2026)
**Version:** 1.0 · November 2026

---

## 1. Introduction

### 1.1 Purpose
This document specifies the functional and non-functional requirements of the system described in the approved FYDP proposal. It is the reference for design (doc 03), implementation and the evaluation in Stage 8.

### 1.2 Scope
The system automates the early client-acquisition pipeline for freelancers and small software agencies:

1. scheduled lead collection from permitted sources,
2. recency filtering and de-duplication,
3. AI lead scoring with manual verification,
4. personalised email outreach with tracking and opt-out,
5. a text/voice conversational agent that gathers requirements and hands off to a human,
6. requirement extraction and meeting scheduling,
7. a web dashboard (CRM) for all of the above.

Items 1–4, 6 (extraction) and 7 are **core scope**. The voice agent and calendar scheduling are **extended scope**. Proposal §4 lists what is out of scope: LinkedIn/Upwork/Fiverr collection, PSTN calling, any paid API or service, payment processing and contract generation.

### 1.3 Definitions
| Term | Meaning |
|---|---|
| Lead | A public post or page in which an organisation or person seeks software work that the agency could deliver |
| Qualified lead | A lead whose score ≥ threshold, or that a reviewer verified as relevant |
| Reviewer / representative | Human member of the agency who verifies leads, follows up and takes hand-offs |
| Suppression list | Hashed list of contacts that opted out or asked for deletion; never collected or contacted again |
| Hand-off | Transfer of a conversation from the agent to a human representative |
| Agent-Reach | Open-source CLI (github.com/Panniantong/Agent-Reach) that gives AI agents uniform JSON access to web platforms; used here behind a compliance gate |

---

## 2. Overall description

### 2.1 Stakeholders and user classes
| Stakeholder | Goals | Interaction |
|---|---|---|
| Agency owner / freelancer | Steady flow of relevant projects at low cost | Configures sources and services; reviews qualified leads |
| Human representative (reviewer) | Spend time only on promising leads; get a clear requirements brief before calls | Labels leads, reads summaries, takes hand-offs, books meetings |
| Lead / prospective client | Get a relevant, honest offer; be able to opt out; reach a human | Receives email; may open a voice/text session |
| Supervisor / evaluators | Verifiable metrics, ethical compliance | Read reports, audit samples |

### 2.2 Operating environment
* One team laptop runs the pilot server (≥ 16 GB RAM; GPU with ≥ 6 GB VRAM preferred). The system also runs CPU-only, with higher latency.
* Python 3.10+, FastAPI, MongoDB Community, Groq API (hosted LLM), React (browser).
* Pilot access through Cloudflare Tunnel (free).

### 2.3 Constraints
* **C1 Zero cost:** only free and open-source software and free tiers (proposal §6).
* **C2 Permitted sources only:** a documented public API, or explicit permission for automated access (proposal Stage 1).
* **C3 Human-in-the-loop:** the system never finalises a price or accepts a project.
* **C4 Disclosure:** every automated email or call identifies itself as automated and offers a human alternative.
* **C5 Privacy:** GDPR principles for EU/UK leads and CAN-SPAM for US leads (doc 04).

### 2.4 Assumptions
* Free API quotas (Reddit, GitHub, Algolia, Gmail SMTP) stay available at their current levels during the project.
* Reviewers can label roughly 300–500 leads between Nov and Jan, enough to train the supervised scorer.

---

## 3. Functional requirements

Priority: **M** = must (core), **S** = should, **C** = could (extended).
Status: ✅ implemented (Nov 2026) · 🟡 partial · ⏳ planned (per Gantt).

### 3.1 Lead collection & filtering (Task 3, Oct–Nov)
| ID | Requirement | Pri | Status |
|---|---|---|---|
| FR-LC-1 | The system shall collect leads on a configurable schedule (default every 3 h) from each enabled source | M | ✅ |
| FR-LC-2 | Sources shall be declared in a config file with kind, options and an enabled flag | M | ✅ |
| FR-LC-3 | Collectors shall use only documented APIs or permitted feeds: HN Algolia, Reddit OAuth API, GitHub REST, RSS, and Agent-Reach `web`/`github` | M | ✅ |
| FR-LC-4 | Login-based or ToS-prohibited channels (e.g. LinkedIn) shall be refused in code, whatever the config says | M | ✅ |
| FR-LC-5 | Each item shall be normalised: canonical URL, clean text, keywords, remote flag, company guess, published contact channels | M | ✅ |
| FR-LC-6 | Items whose ORIGINAL publication date (UTC) is older than `RECENCY_DAYS`, or that have no trustworthy publication date (missing, invalid, ambiguous, future, or only a search-index/updated/crawl date), shall be rejected for every source. The window is re-checked before scoring, display and export | M | ✅ |
| FR-LC-7 | Duplicates shall be detected in three ways: same source item, exact text fingerprint, and near-duplicate (SimHash + fuzzy match). Re-sightings shall be merged into the existing lead | M | ✅ |
| FR-LC-8 | Leads whose contact is on the suppression list shall not be stored | M | ✅ |
| FR-LC-9 | Every run shall record per-source counts (fetched, inserted, duplicates, stale, undated, suppressed, errors) | M | ✅ |
| FR-LC-10 | Raw collector output shall be kept for 30 days for auditing, then expire automatically | S | ✅ |
| FR-LC-11 | A qualified lead with a website but no email may be enriched by reading the company's own contact/about pages (respecting robots.txt; only the company's own published addresses) | S | ✅ |

### 3.2 AI lead scoring & manual verification (Task 4, Nov–Jan)
| ID | Requirement | Pri | Status |
|---|---|---|---|
| FR-SC-1 | Each new lead shall receive a relevance score in [0,1] and a rationale | M | ✅ |
| FR-SC-2 | Phase (i) scoring shall use an LLM via the Groq API (model set in `.env`) with a weighted 5-criterion rubric and validated JSON output; job seekers, non-technical and non-hiring posts score 0; ambiguous posts are `uncertain` | M | ✅ |
| FR-SC-3 | When the LLM is unavailable the system shall fall back to a transparent heuristic scorer. The heuristic score shall always be stored as a baseline | M | ✅ |
| FR-SC-4 | Reviewers shall label leads relevant or irrelevant in the dashboard. A label overrides the model's status | M | ✅ |
| FR-SC-5 | Every label change shall be stored in an audit collection with reviewer and timestamp | M | ✅ |
| FR-SC-6 | Labels shall be exportable (CSV/JSON) for training and evaluation | M | ✅ |
| FR-SC-7 | An evaluation script shall report precision, recall, F1 and ROC-AUC of each scorer against the labels | M | ✅ |
| FR-SC-8 | Phase (ii): train a supervised classifier (sentence-transformer embeddings + metadata, scikit-learn) and compare it with the LLM and heuristic on a held-out set | M | ⏳ Dec–Jan |

### 3.3 Email outreach & tracking (Task 5, Jan–Feb)
| ID | Requirement | Pri | Status |
|---|---|---|---|
| FR-EM-1 | Generate a personalised email for each qualified lead from its context. A human approves it before sending | M | ⏳ |
| FR-EM-2 | Send through a free SMTP account within its daily limit, with a rate limiter | M | ⏳ |
| FR-EM-3 | Every email identifies the sender, states that it was drafted with automation, offers a human contact and contains a one-click opt-out link | M | ⏳ |
| FR-EM-4 | Track delivery, opens (pixel), clicks (redirect), replies (IMAP) and opt-outs | M | ⏳ |
| FR-EM-5 | A/B comparison of personalised emails against a non-personalised baseline | M | ⏳ |

### 3.4 Conversational / voice agent (Task 6, Jan–Mar)
| ID | Requirement | Pri | Status |
|---|---|---|---|
| FR-VA-1 | A text-chat agent shall gather project requirements using the same LLM pipeline | M | ⏳ |
| FR-VA-2 | A browser voice session (WebRTC) shall be opened from a link in the email: faster-whisper STT, a small LLM, Piper TTS | C | ⏳ |
| FR-VA-3 | The agent shall disclose that it is automated at the start of each session and ask consent before recording | M | ⏳ |
| FR-VA-4 | The agent shall hand off when the client asks for a human, raises pricing or contracts, shows confusion or frustration, or when its confidence < threshold | M | ⏳ |

### 3.5 Requirement extraction & calendar (Task 7, Feb–Apr)
| ID | Requirement | Pri | Status |
|---|---|---|---|
| FR-RE-1 | Summarise transcripts into a structured brief: scope, platform, timeline, budget range, constraints | M | ⏳ |
| FR-RE-2 | Create meetings through the Google Calendar API | C | ⏳ |

### 3.6 Dashboard / CRM (Task 8, Apr–May; minimal version built early per Stage 3)
| ID | Requirement | Pri | Status |
|---|---|---|---|
| FR-DB-1 | List, filter, search and sort leads; show detail, score, rationale and contact | M | ✅ |
| FR-DB-2 | Keyboard-driven labelling for fast verification | S | ✅ |
| FR-DB-3 | Overview of counts and recent runs with per-source errors | M | ✅ |
| FR-DB-4 | Show the configured sources and the Agent-Reach compliance gate | S | ✅ |
| FR-DB-5 | Handle opt-out / deletion requests (suppress and purge) | M | ✅ |
| FR-DB-6 | Views for conversations, requirement briefs, projects and meetings | M | ⏳ |
| FR-DB-7 | Authentication for representatives | M | ⏳ (before the pilot is exposed through a tunnel) |

---

## 4. Non-functional requirements
| ID | Category | Requirement | Measured by |
|---|---|---|---|
| NFR-1 | Data quality | < 5 % duplicate or stale leads | Audit of ≥ 200 leads (`scripts/audit_leads.py` + manual sheet) |
| NFR-2 | Scoring quality | Precision and recall ≥ 0.75 on a held-out labelled set | `scripts/eval_scoring.py` |
| NFR-3 | Latency | Voice agent median turn latency ≤ 4 s | ≥ 30 role-play calls, CPU and GPU |
| NFR-4 | Task completion | ≥ 80 % of scripted calls complete | Same |
| NFR-5 | Usability | SUS score reported; task success and time-on-task | Study with ≥ 5 participants |
| NFR-6 | Cost | Nil running cost | Bill of materials |
| NFR-7 | Robustness | One failing source must not stop the others; errors are visible in the dashboard | Run log |
| NFR-8 | Privacy | Suppression stores hashes only; raw data TTL 30 days; deletion on request | Code review, doc 04 |
| NFR-9 | Politeness | Respect each API's rate limit and robots.txt; descriptive User-Agent | Code review |
| NFR-10 | Maintainability | New source = one collector class + one YAML entry; automated tests for every collector | Test suite |

---

## 5. Use cases (summary)

**UC-1 Scheduled collection.** *Actor:* scheduler. The scheduler fires, each enabled collector fetches, the pipeline filters and stores, and a run report is written. *Alternative:* a source fails; its error is recorded and the other sources continue.

**UC-2 Verify leads.** *Actor:* reviewer. The reviewer opens Lead review, filters to "Needs label", sorts by score, reads a lead and presses r or i; the label is saved and the next lead is selected.

**UC-3 Export labels / evaluate.** *Actor:* team member. They download labels.csv, or run `eval_scoring.py` to get P/R/F1/AUC for the LLM and heuristic scorers.

**UC-4 Opt-out / deletion request.** *Actor:* reviewer, on behalf of a contact. They enter the email or domain; its hash is suppressed and matching leads are deleted. Future collection skips it.

**UC-5 Outreach → conversation → hand-off** (Tasks 5–7). An email goes out → the lead opens a session → the agent discloses it is automated and gathers requirements → it hands off on a trigger → a brief is saved → a meeting is booked.

---

## 6. Requirements elicitation plan (Stage 1)

The proposal requires requirements to be gathered from practising freelancers and small agencies. The instrument below is ready to use. **Findings must come from real interviews.** Record them in §6.3; do not fill that section with assumed answers.

### 6.1 Participants
5–8 participants: freelancers (Fiverr/Upwork/independent) and owners of 2–20-person software houses. Recruit through the department's industry contacts and alumni.

### 6.2 Interview guide (20–30 min, semi-structured)
1. How do you currently find new clients? Which channels give the best leads?
2. How many hours a week do you spend finding and qualifying leads?
3. What makes a lead "good" for you? (budget, tech stack, remote, timeline, region, project size)
4. What makes you discard a lead immediately?
5. How do you first contact a lead? What response rate do you see?
6. Would you send an email drafted by AI if you could edit it first? What would make you trust it?
7. How do you feel about an automated agent speaking to a prospect first? When must a human take over?
8. What information do you need before a first call with a client?
9. Which tools do you use today (CRM, spreadsheets, Apollo, etc.), and what do they cost?
10. Rank these features: lead discovery, scoring, email drafting, requirement summary, meeting booking, voice agent.

### 6.3 Findings (to be completed by the team)
| # | Participant type | Key needs | Impact on requirements |
|---|---|---|---|
| P1 | | | |
| P2 | | | |
| … | | | |

Requirements changed after the interviews must be marked here and versioned in this document.
