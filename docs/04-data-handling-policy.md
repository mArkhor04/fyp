# 04 — Data-Handling Policy

**Gantt task:** Task 1/2, written at Stage 1 as required by the proposal ("A data-handling policy covering consent, opt-out, retention and deletion is written at this stage and drives the data model").
**Applies to:** all data collected, generated or stored by the system during development and the pilot.
**Owner:** project team; reviewed by the supervisor.

> This is an academic project policy aligned with GDPR principles and CAN-SPAM. It is not legal advice; the team should have it reviewed by the supervisor before the pilot.

## 1. Principles
1. **Lawful sources only.** We collect only from sources that offer a documented public API or have given explicit permission (doc 05). No logged-in scraping and no bypassing of access controls.
2. **Data minimisation.** We store the post itself and the contact channels **the poster published in it**. We do not build profiles of individuals, buy data or guess email addresses.
3. **Purpose limitation.** The data is used only to identify, score and contact potential clients for software services, and for project evaluation.
4. **Transparency.** Every automated email or call says it is automated, names the sender and offers a human contact and an opt-out.
5. **Human oversight.** No price or project is agreed automatically. Every outreach email is approved by a human before sending.

## 2. Lawful basis (GDPR, EU/UK leads)
* **Legitimate interest** for contacting a *business* that publicly asked for software services, through the channel it published. The balancing test is recorded below.
* **Consent** for recording calls and storing transcripts (asked at the start of every voice/text session).

**Legitimate-interest assessment (summary).**
* *Purpose:* answering a public request for software services.
* *Necessity:* contact is the only way to respond.
* *Balancing:* the poster invited responses in a public forum; we use only the channel they published; one initial message plus at most one follow-up; immediate opt-out; no sensitive data.
* *Outcome:* acceptable for B2B posts. Posts by private individuals that do not mention a business purpose are not contacted by email (reply on the platform instead).

## 3. CAN-SPAM (US leads)
Each commercial email will: use accurate From and Reply-To headers; have a non-deceptive subject line; identify itself as a business solicitation; include a valid postal address; include a working opt-out link that is honoured immediately (the legal maximum is 10 business days); and never be sent to a suppressed address.

## 4. What is stored, and for how long
| Data | Where | Retention |
|---|---|---|
| Raw collector output | `raw_items` | 30 days (automatic TTL index) |
| Lead (post text, published contact, scores, labels) | `leads` | 12 months after last activity, then deleted (cleanup job to be added before the pilot) |
| Opt-out / deletion requests | `suppression` | Indefinitely, **as a SHA-256 hash only**, so we can keep honouring the request |
| Emails and tracking events (Task 5) | `messages` | 12 months |
| Call recordings | not stored by default | Audio is processed in memory. Recording is kept only with explicit consent, and for at most 90 days |
| Transcripts and extracted requirements | `conversations`, `requirements` | Transcript: 90 days after extraction unless the client agrees otherwise. Requirement brief: project duration |
| Evaluation datasets (exported labels, audit sheets) | team drive | Pseudonymised (emails removed) before sharing; deleted at project end |

## 5. Opt-out, objection and deletion
* **Opt-out link / reply "unsubscribe" / verbal request in a call** → `POST /api/suppression` with the address. The hash is stored, matching leads are deleted, and no further contact or collection follows.
* **Erasure request** → same as above, plus deletion of messages, conversations and requirements linked to that contact. Confirmed to the requester within 30 days.
* **Domain-level opt-out** ("don't contact anyone at acme.com") → suppress the domain.
* The suppression check runs **before** a lead is stored and **before** every send.

## 6. Security
* The database binds to localhost only. The tunnel exposes only the dashboard and the public tracking/opt-out/voice routes, and only once authentication is enabled.
* Secrets live only in `.env` (never committed). The Gmail account uses an app password, not the main password.
* Team members' laptops use disk encryption. Exported datasets are pseudonymised.
* Access is limited to the four team members and the supervisor.

## 7. Agent-Reach specific rules
* Only the `web` and `github` channels are used (code-enforced allow-list).
* The team will **not** run `agent-reach login` or import browser sessions for any platform as part of this project.
* `web read` is used only on a lead's own company site (at most 3 pages; robots.txt checked first).

## 8. Breach handling
If personal data is exposed: stop the server, rotate credentials, record what was exposed, inform the supervisor within 24 h, and notify affected contacts where required.

## 9. Review
This policy is reviewed at each Gantt milestone and before the pilot starts. Changes are versioned in git.


## External processors (added Dec 2026)

Moving the LLM from local Ollama to the **Groq API** means lead text is now sent to a third party.
* **What is sent:** the post's title and text (max 6,000 characters) and its source name, for classification; for content generation, only our own marketing brief. Nothing else from the database is sent.
* **What is not sent:** suppression-list entries, labels, reviewer names, enrichment results.
* **Before the pilot:** the team must read Groq's current terms, privacy policy and data-retention settings, record them here, and get the supervisor's sign-off. If that is not acceptable, set `SCORING_BACKEND=heuristic` and no lead text leaves the machine.
* Publishing integrations (X, Facebook, Google) send only our own content, never lead data.
