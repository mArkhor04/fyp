"""Rubric-prompted relevance scoring with a locally hosted open-weight LLM (Ollama).

Phase (i) of the proposal's Stage 4: no labelled data exists yet, so an LLM
prompted with an explicit rubric produces an initial score + rationale.
Reviewers then verify leads in the dashboard; those labels train the
supervised classifier in phase (ii) (Dec-Jan).
"""

from __future__ import annotations

import json
import re

import httpx

from ..config import Settings
from ..models import Score

RUBRIC = """You are a lead-qualification assistant for a small software agency.
Agency services: {services}.

Judge whether the POST below is a promising CLIENT LEAD for this agency: someone
who needs software work done that the agency could deliver (as a contractor,
freelancer, outsourced team or project-based hire).

Score 0-100 using this rubric (add the points that apply, cap at 100):
- 30: the poster is hiring / seeking someone to build or maintain software (not a job seeker advertising themselves)
- 20: the work matches the agency services
- 15: contract, freelance, project-based or outsourcing is acceptable (not full-time employment only)
- 10: remote work is acceptable
- 10: scope is reasonably clear (what to build, platform, or deliverables)
- 10: a budget, rate or timeline is mentioned
- 5: a contact channel is given (email, form, or reply instruction)
Hard rules: a job seeker / "[For Hire]" / "SEEKING WORK" post scores at most 5.
A full-time, on-site-only employee role scores at most 35.

Return ONLY a JSON object with these keys:
{{"score": <int 0-100>, "is_client_lead": <bool>, "project_type": "<web|mobile|backend|ai_ml|ecommerce|devops|other|none>",
 "services_matched": [<strings>], "remote_ok": <bool|null>, "engagement": "<contract|freelance|fulltime|unclear>",
 "budget_mentioned": <bool>, "rationale": "<one or two sentences>"}}

POST (source: {source})
Title: {title}
Text:
{text}
"""

JSON_RE = re.compile(r"\{.*\}", re.S)


class LLMUnavailable(RuntimeError):
    pass


class OllamaScorer:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.s = settings
        self.client = client or httpx.Client(timeout=settings.ollama_timeout)

    def available(self) -> bool:
        try:
            r = self.client.get(f"{self.s.ollama_url}/api/tags", timeout=3)
            names = {m.get("name") for m in r.json().get("models", [])}
            return r.status_code == 200 and (self.s.ollama_model in names or
                                             f"{self.s.ollama_model}:latest" in names)
        except (httpx.HTTPError, ValueError):
            return False

    def prompt(self, lead: dict) -> str:
        return RUBRIC.format(
            services=self.s.agency_services,
            source=lead.get("source", ""),
            title=(lead.get("title") or "")[:300],
            text=(lead.get("text") or "")[:4000],
        )

    def score(self, lead: dict) -> Score:
        payload = {
            "model": self.s.ollama_model,
            "messages": [{"role": "user", "content": self.prompt(lead)}],
            "format": "json",
            "stream": False,
            "options": {"temperature": 0, "num_ctx": 4096},
        }
        try:
            r = self.client.post(f"{self.s.ollama_url}/api/chat", json=payload)
            r.raise_for_status()
            content = r.json()["message"]["content"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise LLMUnavailable(str(exc)) from exc
        data = parse_json(content)
        raw = data.get("score", 0)
        try:
            value = max(0.0, min(100.0, float(raw))) / 100.0
        except (TypeError, ValueError):
            value = 0.0
        return Score(
            value=round(value, 4),
            backend=f"llm:{self.s.ollama_model}",
            rationale=str(data.get("rationale", ""))[:600],
            features={k: v for k, v in data.items() if k not in ("score", "rationale")},
        )


def parse_json(content: str) -> dict:
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        m = JSON_RE.search(content or "")
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return {}
