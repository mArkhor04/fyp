# 02 — Literature & Tool Review

**Gantt task:** Task 1, Requirements & Literature Review (Aug–Sep 2026)

> **Note to the team:** check every reference against the original paper or page (title, venue, year) before submission, and add page numbers where your department's citation style requires them. Entries marked *(proposal)* are already cited in the proposal.

---

## 1. Commercial lead-generation and sales-engagement platforms

**Apollo.io** *(proposal)* combines a large B2B contact database with sequences (multi-step email outreach), engagement tracking and CRM sync. Similar products include ZoomInfo, Lusha, Hunter.io and Lemlist. All of them share three limits that matter to our target users:

* **Cost.** They are subscription-priced per seat or credit, which is significant for an individual freelancer or a 3-person agency in Pakistan.
* **Different lead model.** They search a *database of people*: they find decision-makers at companies matching a profile. Our users need *demand signals*, i.e. posts in which someone is actively asking for software work right now. Such signals live in hiring threads, community boards and tender portals, not in contact databases.
* **No requirements stage.** They stop at the meeting. None of them gathers and structures a client's project requirements before a human gets involved.

Our system therefore finds intent-bearing posts, scores them for fit and adds a requirements-gathering agent. It uses only free and self-hosted components.

## 2. Collecting leads from the web

### 2.1 Platform terms and documented APIs
Platform terms strongly limit automated collection. LinkedIn's User Agreement prohibits scraping and automated access. Upwork and Fiverr do the same for their marketplaces. This is why the proposal places them out of scope. Sources with documented free APIs and active hiring communities include:

* **Hacker News.** The monthly *Who is hiring?* and *Freelancer? Seeking freelancer?* threads, searchable through the public Algolia HN Search API.
* **Reddit.** r/forhire, r/hiring, r/jobbit and others, through the official OAuth Data API.
* **GitHub.** Issues that offer paid work or bounties, through the REST search API.
* **Public procurement / RFP portals** that publish RSS feeds.

### 2.2 Agent-based web access: Agent-Reach
Agent-Reach (Panniantong, open source, MIT licence) is a CLI that gives LLM agents one JSON interface (`agent-reach <channel> <action>`) to many platforms. Each action has an ordered list of backends with automatic fallback (e.g. Jina Reader, then Exa, for reading web pages). It is attractive for this project because:

1. our agent pipeline gets a single output schema (`{ok, items[{title,url,author,published_at,text}], error{code}}`) and stable error codes for many sources;
2. its `web read` action turns arbitrary company pages into clean text an LLM can use, which we use for contact enrichment;
3. upstream tool breakage is handled by its fallback lists rather than by our code.

It also brings a compliance risk. The README states that login-based channels (Reddit, LinkedIn, X, Facebook, Instagram, XiaoHongShu, Boss) work by running a dedicated browser that re-uses the user's logged-in session. That is browser automation of a personal account, not a documented API. It conflicts with proposal constraint C2 and, for LinkedIn, with the explicit out-of-scope list. **Design decision:** we wrap Agent-Reach behind a code-level allow-list. Only the `github` and `web` channels are allowed, and the other channels are refused even if enabled in config (doc 03 §4.3, doc 05). Reddit is collected through its official API instead.

### 2.3 De-duplication
The same need is often cross-posted or re-posted with small edits. Exact hashing of normalised text catches copies. Near-duplicates need locality-sensitive hashing:

* **SimHash** (Charikar, 2002) maps a document to a 64-bit fingerprint, so that near-identical documents differ in only a few bits. Manku, Jain & Das Sarma (2007) showed at web-crawl scale that a Hamming distance of k ≤ 3 on 64-bit SimHash detects near-duplicate pages effectively.
* **MinHash** (Broder, 1997) estimates Jaccard similarity of shingle sets and is the main alternative.

Short posts give unstable fingerprints. We therefore confirm SimHash candidates with a token-set fuzzy string ratio (rapidfuzz) and require similar text lengths. We also fall back to a same-author + similar-title check.

## 3. Lead scoring

### 3.1 Classical lead scoring
Lead scoring ranks prospects by their likelihood to convert. Rule-based "points" models (e.g. +10 for a budget mention) are transparent but hand-tuned. Machine-learning approaches learn from historical outcomes. Duncan & Elkan (2015) modelled a sales funnel probabilistically to prioritise leads. Nygård & Mezei (2020) compared ML classifiers for automated B2B lead scoring and found that tree ensembles performed well on CRM data. D'Haen & Van den Poel (2013) proposed an iterative B2B prospect-prediction framework.

All of these assume a labelled history of converted and unconverted leads, which a new agency does not have. This *cold-start* problem motivates our two-phase design.

### 3.2 LLMs as zero-shot annotators
Gilardi, Alizadeh & Kubli (2023) found that ChatGPT's zero-shot annotations beat crowd-workers on several text-classification tasks, at a fraction of the cost. This supports **phase (i)**: an open-weight LLM (Llama 3.1 8B / Qwen2.5 7B via Ollama) prompted with an explicit rubric gives initial relevance scores and rationales.

The risks are prompt sensitivity and confident errors. We mitigate them by:

* using a points-based rubric with hard caps (e.g. job-seeker posts ≤ 5),
* forcing JSON output at temperature 0,
* keeping a heuristic baseline,
* having humans verify the leads.

### 3.3 From weak to supervised labels
Weak supervision (Ratner et al., 2017, *Snorkel*) treats heuristics and models as noisy labellers whose output can bootstrap training data. Uncertainty-based active learning (Settles, 2009) suggests that reviewers should label the leads the model is least sure about.

In **phase (ii)** (Dec–Jan), a scikit-learn classifier is trained on verified labels using sentence-embedding features (Sentence-BERT; Reimers & Gurevych, 2019) plus metadata features (source, remote, budget, contact present). It is compared with the LLM and heuristic scorers on a held-out set by precision, recall, F1 and ROC-AUC.

## 4. Outreach and email compliance
Personalisation is widely reported to raise reply rates in cold outreach, but evidence is mostly industry data. We therefore test it directly with an A/B comparison against a non-personalised baseline (Objective 3). Legal frameworks:

* **CAN-SPAM Act (US, 2003):** accurate header and sender information, non-deceptive subject lines, a physical address, a working opt-out honoured within 10 business days.
* **GDPR (EU 2016/679) / UK GDPR:** lawful basis (legitimate interest needs a documented balancing test for B2B contact), data minimisation, storage limitation, the right to erasure and the right to object to direct marketing.

## 5. Conversational agents and speech

* **Task-oriented dialogue.** MultiWOZ (Budzianowski et al., 2018) *(proposal)* is the standard multi-domain benchmark. Its slot-filling structure (domain → slots → values) maps onto our requirement slots: scope, platform, timeline, budget range and constraints.
* **Speech-to-text.** Whisper (Radford et al., 2023) *(proposal)* is a robust multilingual ASR model trained on 680k hours of weakly supervised audio. *faster-whisper* re-implements it on CTranslate2 for faster CPU/GPU inference.
* **Text-to-speech.** Piper *(proposal)* is a fast, local neural TTS system suited to low-latency voice loops.
* **Serving.** Ollama *(proposal)* serves quantised open-weight LLMs locally (Llama 3 family, Grattafiori et al., 2024; Qwen2.5, Qwen Team, 2024).
* **Latency budget.** A voice turn is ASR, then LLM first tokens, then TTS. Streaming the LLM output into TTS sentence by sentence keeps median turn latency under the 4 s target on consumer hardware. This is to be measured on CPU and GPU in Task 6.
* **Human hand-off.** Our triggers (request for a human, pricing or contract topics, confusion or frustration, low confidence) follow common practice in customer-service bots. They also enforce the proposal's human-in-the-loop boundary.

## 6. Evaluation methods

* **Summaries:** ROUGE-L (Lin, 2004) *(proposal)* against reference briefs, plus two human raters scoring correctness and coverage, with inter-rater agreement reported (Cohen's κ).
* **Usability:** System Usability Scale (Brooke, 1996) *(proposal)*, task success and time-on-task with ≥ 5 participants.

## 7. Gap addressed
No free tool that we reviewed combines, for small service providers:

1. intent-based lead discovery from permitted sources,
2. cold-start AI scoring that moves to a supervised model as verified labels accumulate,
3. compliant outreach with tracking,
4. an automated, disclosed requirements-gathering conversation with human hand-off,

all running at zero cost on team hardware.

---

## References
1. Apollo.io. Sales intelligence and engagement platform. https://www.apollo.io *(proposal)*
2. Panniantong. *Agent-Reach: internet access for AI agents* (v1.6.x). https://github.com/Panniantong/Agent-Reach
3. Charikar, M. S. (2002). Similarity estimation techniques from rounding algorithms. *STOC 2002*.
4. Manku, G. S., Jain, A., & Das Sarma, A. (2007). Detecting near-duplicates for web crawling. *WWW 2007*.
5. Broder, A. Z. (1997). On the resemblance and containment of documents. *Compression and Complexity of Sequences*.
6. Duncan, B. A., & Elkan, C. P. (2015). Probabilistic modeling of a sales funnel to prioritize leads. *KDD 2015*.
7. Nygård, R., & Mezei, J. (2020). Automating lead scoring with machine learning: An experimental study. *HICSS 2020*.
8. D'Haen, J., & Van den Poel, D. (2013). Model-supported business-to-business prospect prediction based on an iterative customer acquisition framework. *Industrial Marketing Management*, 42(4).
9. Gilardi, F., Alizadeh, M., & Kubli, M. (2023). ChatGPT outperforms crowd workers for text-annotation tasks. *PNAS*, 120(30).
10. Ratner, A., et al. (2017). Snorkel: Rapid training data creation with weak supervision. *PVLDB*, 11(3).
11. Settles, B. (2009). *Active Learning Literature Survey*. University of Wisconsin–Madison, CS Tech. Report 1648.
12. Reimers, N., & Gurevych, I. (2019). Sentence-BERT: Sentence embeddings using Siamese BERT-networks. *EMNLP-IJCNLP 2019*.
13. Budzianowski, P., et al. (2018). MultiWOZ — a large-scale multi-domain Wizard-of-Oz dataset for task-oriented dialogue modelling. *EMNLP 2018*. *(proposal)*
14. Radford, A., et al. (2023). Robust speech recognition via large-scale weak supervision. *ICML 2023*. *(proposal)*
15. Grattafiori, A., et al. (2024). The Llama 3 herd of models. arXiv:2407.21783.
16. Qwen Team (2024). Qwen2.5 technical report. arXiv:2412.15115.
17. Lin, C.-Y. (2004). ROUGE: A package for automatic evaluation of summaries. *ACL Workshop: Text Summarization Branches Out*. *(proposal)*
18. Brooke, J. (1996). SUS: A "quick and dirty" usability scale. In *Usability Evaluation in Industry*. *(proposal)*
19. Regulation (EU) 2016/679 (General Data Protection Regulation).
20. Controlling the Assault of Non-Solicited Pornography And Marketing (CAN-SPAM) Act of 2003, 15 U.S.C. §7701 et seq.
21. Open-source projects: Ollama, faster-whisper (SYSTRAN), Piper TTS, rapidfuzz, APScheduler, FastAPI, MongoDB Community Edition. *(proposal)*
