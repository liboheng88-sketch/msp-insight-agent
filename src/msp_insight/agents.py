"""Strands agents (model-backed steps): Advisor and Writer.

Both agents receive numbers only as evidence ids plus their display values,
and must cite them as ``[[ev:<id>]]``. They never compute or type figures.
"""

from __future__ import annotations

import json
import os
from typing import Literal

from pydantic import BaseModel, Field
from strands import Agent
from strands.models import BedrockModel

from .analysis import AnalysisResult
from .evidence import EvidenceStore
from .review import Recommendation

REGION = os.environ.get("AWS_REGION", "us-east-1")


def _model(role: str) -> BedrockModel:
    """role: 'advisor' | 'writer'. Model ids come from env (no default on purpose):
    MSP_ADVISOR_MODEL_ID / MSP_WRITER_MODEL_ID, falling back to MSP_MODEL_ID."""
    model_id = os.environ.get(f"MSP_{role.upper()}_MODEL_ID") or os.environ.get("MSP_MODEL_ID", "")
    if not model_id:
        raise RuntimeError(f"no model configured for {role} (set MSP_{role.upper()}_MODEL_ID)")
    kw = {}
    if os.environ.get("MSP_GUARDRAIL_ID"):
        kw.update(guardrail_id=os.environ["MSP_GUARDRAIL_ID"],
                  guardrail_version=os.environ.get("MSP_GUARDRAIL_VERSION", "DRAFT"))
    return BedrockModel(model_id=model_id, region_name=REGION, temperature=0.2, max_tokens=8000, **kw)


def facts_block(analysis: AnalysisResult, store: EvidenceStore) -> str:
    rows = [{"evidence_id": ev.evidence_id, "metric": k, "display": ev.display(), "derivation": ev.derivation}
            for k, ev in analysis.metrics.items()]
    findings = [f.__dict__ for f in analysis.findings]
    return json.dumps({"metrics": rows, "findings": findings, "unavailable": analysis.unavailable},
                      ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- Advisor

class RecModel(BaseModel):
    title: str
    resource_ids: list[str] = Field(min_length=1)
    owner: Literal["customer", "msp", "joint"]
    due: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    priority: Literal["P1", "P2", "P3"]
    evidence_ids: list[str] = Field(min_length=1)
    rationale: str
    action_type: Literal["remove_resource", "configure", "purchase", "investigate", "other"] = Field(
        description="remove_resource only when the action deletes/releases/terminates the listed resources; "
                    "then next month's inventory verifies completion")


class AdvisorOutput(BaseModel):
    recommendations: list[RecModel]


ADVISOR_PROMPT = """You are the Advisor in an AWS MSP reporting pipeline.
Input: deterministic metrics and findings (each with evidence_id) and last period's
recommendations with a data-derived status.
Produce prioritized, actionable recommendations:
- Only use resource ids and evidence ids that appear in the input. Never invent ids or numbers.
- P1 = security high severity or largest cost impact; P2 = medium; P3 = hygiene.
- Carry forward still-open recommendations from last period instead of duplicating them.
- Never recommend destructive actions as automatic; phrase them as actions for the owner to confirm.
- rationale must not contain digits; write each figure as its token inside a plain sentence, for example
  "There are [[ev:<id>]] console users without MFA". A token is replaced by its value in the report, so never
  use a token as a citation or as the subject of a verb ("[[ev:<id>]] confirms/shows ..." reads "6 confirms ...").
- title states the action only (e.g. "Purchase a Compute Savings Plan"); put the expected benefit in rationale.
- Do not create recommendations about our own data collection (e.g. a report that was still generating).
- Do not recommend buying a support plan or any product only because a data source was unavailable.
- A savings figure may only come from sp_rec_* evidence; otherwise describe the action without an amount.
"""


def run_advisor(analysis: AnalysisResult, store: EvidenceStore, previous: list[dict], period_end: str) -> list[Recommendation]:
    agent = Agent(model=_model("advisor"), system_prompt=ADVISOR_PROMPT, callback_handler=None)
    prompt = (f"Report period ends {period_end}. Due dates must be after it.\n"
              f"FACTS:\n{facts_block(analysis, store)}\n"
              f"PREVIOUS_RECOMMENDATIONS:\n{json.dumps(previous, ensure_ascii=False)}")
    out: AdvisorOutput = agent(prompt, structured_output_model=AdvisorOutput).structured_output
    return [Recommendation(**r.model_dump()) for r in out.recommendations]


# ---------------------------------------------------------------- Writer

WRITER_PROMPT = """You are the Writer for a customer-facing monthly AWS service report (Chinese).
Structure (总-分-总): 本月概览 / 成本分析 / 资源与闲置 / 安全评估 / 上期建议跟踪 / 本期优化建议 / 下月计划.
Hard rules:
- Every figure MUST be written as an evidence token [[ev:<evidence_id>]] taken from FACTS. Do not type any digit
  yourself except dates (YYYY-MM or YYYY-MM-DD) and AWS resource ids.
- If a data source is listed under unavailable, say it was not available; never estimate it.
- Do not use internal terms: 审查, 敞口, 工作量, TAM团队, 汇报对象. Say 评估, 风险, 服务内容, 专属技术服务团队.
- Evidence-bound statements (a reviewer rejects violations, paragraph by paragraph):
  * Attribute a cost change to a service ONLY in a paragraph that cites that service's mover*_service and
    mover*_delta tokens. Otherwise just state the totals without saying why they changed.
  * The 90-day key-rotation threshold is evidence too: write it as the iam_key_max_age_days token.
  * Service names that contain digits must be written as their top*_service / mover*_service token.
  * A recommendation section (heading plus body) that mentions savings must cite sp_rec_monthly_savings or an
    idle-resource token inside that same section; otherwise describe the action without the word 节省.
  * Never call spending 异常 (anomalous) and never list guessed causes (可能原因, 或许, 推测).
  * Mention savings (节省 / 降低费用) only with an sp_rec_* token or an idle-resource token in the same paragraph.
  * Do not say costs are on-demand (按需价格) unless both sp_coverage_pct and ri_coverage_pct are cited there.
  * If GuardDuty is not enabled, say so; never describe zero findings as a good security posture.
- Write counts as plain sentences ("共有 [[ev:x]] 台"); never start a sentence with a token and never leave a
  token dangling after a word.
- A token is replaced by its value, so it is never a citation: do not write "[[ev:x]] 确认/显示/表明……"
  (it reads "6 确认……"). Write the fact itself: "共有 [[ev:x]] 名控制台用户未启用 MFA". The RECOMMENDATIONS
  rationale may use citation style; rewrite it, do not copy it.
- A token means exactly its metric. Never reuse a token for a different quantity. For the number of
  recommendations use rec_total / rec_p1 / rec_p2 / rec_p3; for last period's recommendations use
  prev_rec_total / prev_rec_done / prev_rec_partially_done / prev_rec_open / prev_rec_manual.
- In the 上期建议跟踪 table, write each title as the action only (购买 Compute Savings Plan), without the
  expected benefit (以降低计算费用); the status column uses the given status, the note column states facts.
- Never copy a digit from a title, rationale or derivation. Use the matching token instead (the 90-day
  threshold is iam_key_max_age_days, the recommendation look-back window is sp_rec_lookback_days) or leave the
  number out ("轮换超龄访问密钥").
- Never write API error names (anything ending in Exception); just say the data is not available this period.
- Allowed non-figure digits: priority labels (P1, P1-01), 建议 1, numbered headings (### 2.1), section references
  (见第三节 3.1), dates, AWS resource ids, IAM user names and service names exactly as they appear in FACTS.
- Do not describe our internal processes or data-collection problems; the system appendix covers missing data.
- Output Markdown only. Do not add a data-source, data-availability or footer section; the system appends it.
"""


class WriterOutput(BaseModel):
    report_markdown: str = Field(description="The complete customer report in Markdown, starting with '# '. "
                                             "No commentary, no explanation of changes.")


def run_writer(analysis: AnalysisResult, store: EvidenceStore, recs: list[Recommendation],
               tracked: list[dict], customer_label: str, period: str, feedback: list[dict] | None = None) -> str:
    agent = Agent(model=_model("writer"), system_prompt=WRITER_PROMPT, callback_handler=None)
    prompt = (f"Customer: {customer_label}\nPeriod: {period}\n"
              f"FACTS:\n{facts_block(analysis, store)}\n"
              f"RECOMMENDATIONS:\n{json.dumps([r.__dict__ for r in recs], ensure_ascii=False)}\n"
              f"PREVIOUS_STATUS:\n{json.dumps(tracked, ensure_ascii=False)}\n")
    if feedback:
        prompt += (f"REVIEWER_FEEDBACK (rewrite the whole report so that none of these recur):\n"
                   f"{json.dumps(feedback, ensure_ascii=False)}\n")
    out: WriterOutput = agent(prompt, structured_output_model=WriterOutput).structured_output
    return out.report_markdown.strip()
