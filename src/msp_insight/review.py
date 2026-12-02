"""Reviewer rules (deterministic) and renderer.

Writer output is Markdown in which every number is a token ``[[ev:<id>]]``.
Rules R1-R8 are from the design doc; R7 (Bedrock Guardrails) runs in AWS only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .evidence import EvidenceStore

TOKEN = re.compile(r"\[\[ev:([A-Za-z0-9\-]+)\]\]")
# things that legitimately contain digits but are not report figures
ALLOWED_DIGIT_PATTERNS = [
    re.compile(r"\b\d{4}-\d{2}(-\d{2})?\b"),                           # periods and dates
    re.compile(r"\b[a-z]{1,12}-[0-9a-f]{6,}\b"),                        # vol-0abc..., i-0abc..., eipalloc-...
    re.compile(r"\b(?:EC2|S3|RDS|EBS|IAM|GP[23]|IO[12]|P\d+|R\d+)\b", re.I),  # service / tier names
    re.compile(r"^\s*\d+\.\s", re.M),                                   # ordered-list markers
    re.compile(r"^#{1,6}\s*\d+(\.\d+)*\s", re.M),                       # numbered headings
    re.compile(r"\bkey[12]\b"),
]
INTERNAL_TERMS = ["审查", "敞口", "工作量", "TAM团队", "TAM 团队", "汇报对象"]
UNAVAILABLE_HEADING = "## 数据可用性说明"


@dataclass
class Recommendation:
    title: str
    resource_ids: list[str]
    owner: str
    due: str  # YYYY-MM-DD
    priority: str  # P1 | P2 | P3
    evidence_ids: list[str]
    rationale: str = ""


@dataclass
class ReviewResult:
    passed: bool
    issues: list[dict] = field(default_factory=list)  # {rule, detail, route_to}

    def add(self, rule: str, detail: str, route_to: str) -> None:
        self.issues.append({"rule": rule, "detail": detail, "route_to": route_to})
        self.passed = False


def _strip_allowed(text: str) -> str:
    text = TOKEN.sub("", text)
    for p in ALLOWED_DIGIT_PATTERNS:
        text = p.sub("", text)
    return text


def review(draft: str, recommendations: list[Recommendation], store: EvidenceStore,
           unavailable: dict[str, str]) -> ReviewResult:
    res = ReviewResult(passed=True)

    # R1: no free-typed numbers (the system-generated availability section is exempt)
    narrative = draft.split(UNAVAILABLE_HEADING, 1)[0]
    for line_no, line in enumerate(narrative.splitlines(), 1):
        if re.search(r"\d", _strip_allowed(line)):
            res.add("R1", f"line {line_no}: number not backed by evidence token: {line.strip()[:120]}", "writer")

    # R2/R3: every token resolves to evidence of this tenant/period
    for ev_id in TOKEN.findall(draft):
        ev = store.get(ev_id)
        if ev is None:
            res.add("R2", f"unknown evidence id {ev_id}", "writer")
        elif ev.tenant_id != store.tenant_id or ev.period != store.period:
            res.add("R2", f"evidence {ev_id} belongs to another tenant/period", "writer")

    # R5: unavailable data must be declared, never guessed
    if unavailable and UNAVAILABLE_HEADING not in draft:
        res.add("R5", "data sources unavailable but no data-availability section", "writer")

    # R6: customer-facing wording
    for term in INTERNAL_TERMS:
        if term in draft:
            res.add("R6", f"internal term in customer version: {term}", "writer")

    # R8: actionable recommendations
    for i, r in enumerate(recommendations, 1):
        missing = [k for k in ("resource_ids", "owner", "due") if not getattr(r, k)]
        if missing:
            res.add("R8", f"recommendation {i} '{r.title}' missing {missing}", "advisor")
        for ev_id in r.evidence_ids:
            if store.get(ev_id) is None:
                res.add("R8", f"recommendation {i} cites unknown evidence {ev_id}", "advisor")
    return res


def render(draft: str, store: EvidenceStore, unavailable: dict[str, str]) -> str:
    """Substitute evidence tokens with formatted values; append availability section."""
    def sub(m: re.Match) -> str:
        ev = store.get(m.group(1))
        return ev.display() if ev else m.group(0)

    text = TOKEN.sub(sub, draft)
    if unavailable and UNAVAILABLE_HEADING not in text:
        text += "\n\n" + availability_section(unavailable)
    return text


def availability_section(unavailable: dict[str, str]) -> str:
    lines = [UNAVAILABLE_HEADING, "", "以下数据本期未能获取，报告未作推测："]
    lines += [f"- `{k}`：{v}" for k, v in sorted(unavailable.items())]
    return "\n".join(lines)
