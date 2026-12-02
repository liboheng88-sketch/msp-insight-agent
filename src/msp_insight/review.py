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
UNAVAILABLE_HEADING = "## 数据来源与可用性"  # system-generated appendix; exempt from R1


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

    # R9: no unsupported causal, anomaly, speculative, savings or pricing-model claims
    for detail in claim_issues(draft, store):
        res.add("R9", detail, "writer")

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


# Phrases that assert a cause, an anomaly or a saving. Allowed only when the same paragraph
# cites the evidence class that supports them (rule R9).
def _has(prefix: str):
    return lambda metrics: any(m.startswith(prefix) for m in metrics)


CLAIM_RULES = (
    (re.compile(r"驱动|导致|主要由|源于|归因"), _has("mover"), "causal claim needs a month-over-month mover token"),
    (re.compile(r"异常"), _has("anomaly"), "anomaly claim needs anomaly-detection evidence"),
    (re.compile(r"可能原因|可能是由于|或许|推测"), lambda m: False, "speculative cause"),
    (re.compile(r"节省|省下|降低.{0,6}费用"),
     lambda m: any(x.startswith(("sp_rec", "idle_")) for x in m), "savings claim needs evidence"),
    (re.compile(r"按需价格|全额按需"), lambda m: {"sp_coverage_pct", "ri_coverage_pct"} <= m,
     "pricing-model claim needs both SP and RI coverage"),
)


def claim_issues(draft: str, store: EvidenceStore) -> list[str]:
    """R9: unsupported causal / anomaly / speculative / savings statements, checked per paragraph."""
    narrative = draft.split(UNAVAILABLE_HEADING, 1)[0]
    problems = []
    for para in re.split(r"\n\s*\n", narrative):
        metrics = {store.get(i).metric for i in TOKEN.findall(para) if store.get(i)}
        for pattern, supported, why in CLAIM_RULES:
            m = pattern.search(para)
            if m and not supported(metrics):
                problems.append(f"{why}: '{m.group(0)}' in: {para.strip()[:80]}")
    return problems


DATASET_LABELS = {
    "ce_cost_by_service": "AWS Cost Explorer：按服务费用（本月与上月）",
    "ce_sp_coverage": "AWS Cost Explorer：Savings Plans 覆盖率",
    "ce_sp_utilization": "AWS Cost Explorer：Savings Plans 利用率",
    "ce_ri_coverage": "AWS Cost Explorer：预留实例覆盖率",
    "ce_sp_recommendation": "AWS Cost Explorer：Savings Plans 购买建议",
    "ec2_instances": "Amazon EC2：实例清单",
    "ec2_volumes": "Amazon EBS：卷清单",
    "ec2_addresses": "Amazon EC2：弹性 IP 清单",
    "iam_credential_report": "AWS IAM：凭证报告",
    "guardduty_detectors": "Amazon GuardDuty：检测器",
    "guardduty_findings": "Amazon GuardDuty：发现项",
    "health_events": "AWS Health：事件",
}


def availability_section(unavailable: dict[str, str], sources: list[str] | None = None) -> str:
    """System-generated appendix. Raw error text stays in the job record, not in the customer report."""
    from .collectors import friendly_reason

    lines = [UNAVAILABLE_HEADING, ""]
    if sources:
        lines.append("本报告数据来自以下 AWS 接口（只读）：")
        lines += [f"- {DATASET_LABELS.get(s, s)}" for s in sources]
        lines.append("")
    if unavailable:
        lines.append("以下数据本期未能获取，报告未作推测：")
        lines += [f"- {DATASET_LABELS.get(k, k)}：{friendly_reason(v)}" for k, v in sorted(unavailable.items())]
    return "\n".join(lines)
