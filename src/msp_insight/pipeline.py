"""Report pipeline: Collector -> Analysts -> Advisor -> Writer -> Reviewer (loop) -> awaiting TAM approval.

Deterministic steps run as code; Advisor and Writer are Strands agents. The
Reviewer routes failures back to the Writer or Advisor, at most MAX_ROUNDS.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import agents as agents_mod
from .analysis import AnalysisResult, analyze
from .collectors import RawBundle, period_bounds
from .evidence import EvidenceStore
from .review import Recommendation, ReviewResult, availability_section, normalize_wording, render, review
from .tracking import Tracker, evaluate_previous

MAX_ROUNDS = 3


@dataclass
class JobResult:
    tenant_id: str
    period: str
    status: str  # awaiting_approval | review_failed
    rounds: int
    report_markdown: str
    review: ReviewResult
    recommendations: list[Recommendation]
    tracked_previous: list[dict]
    analysis: AnalysisResult
    timings_ms: dict[str, int] = field(default_factory=dict)
    review_history: list[dict] = field(default_factory=list)  # one entry per round: {round, passed, issues}


def _register_rec_counts(analysis: AnalysisResult, store: EvidenceStore, recs: list[Recommendation]) -> None:
    """Counts of recommendations are evidence too, so the Writer never borrows an unrelated number."""
    counts = {"rec_total": len(recs)}
    for p in ("P1", "P2", "P3"):
        counts[f"rec_{p.lower()}"] = sum(1 for r in recs if r.priority == p)
    for metric, n in counts.items():
        analysis.metrics[metric] = store.add(
            prefix="rec", metric=metric, value=n, unit="count", source={"dataset": "advisor", "ref": "pipeline"},
            derivation=f"count(recommendations{'' if metric == 'rec_total' else ' where priority == ' + metric[4:].upper()})",
            raw_ref="pipeline:advisor", raw=[r.title for r in recs])


def _register_previous_counts(analysis: AnalysisResult, store: EvidenceStore, tracked: list[dict]) -> None:
    """Last period's recommendation counts by tracking status, so the Writer never borrows this period's count."""
    if not tracked:
        return
    counts = {"prev_rec_total": len(tracked)}
    for status in ("done", "partially_done", "open", "manual"):
        counts[f"prev_rec_{status}"] = sum(1 for t in tracked if t.get("status") == status)
    for metric, n in counts.items():
        analysis.metrics[metric] = store.add(
            prefix="prev", metric=metric, value=n, unit="count", source={"dataset": "tracking", "ref": "memory"},
            derivation="count(last period's recommendations)" if metric == "prev_rec_total"
            else f"count(last period's recommendations where status == {metric[len('prev_rec_'):]})",
            raw_ref="pipeline:tracking", raw=[[t.get("title"), t.get("status")] for t in tracked])


def run_report(bundle: RawBundle, tracker: Tracker, customer_label: str, out_root: Path | None = None,
               advisor: Callable = agents_mod.run_advisor, writer: Callable = agents_mod.run_writer) -> JobResult:
    t: dict[str, int] = {}

    def lap(name: str, t0: float) -> None:
        t[name] = round((time.monotonic() - t0) * 1000)

    store = EvidenceStore(bundle.tenant_id, bundle.period, out_root)
    t0 = time.monotonic(); analysis = analyze(bundle, store); lap("analysis", t0)

    previous = tracker.load(bundle.tenant_id, bundle.period)
    tracked = evaluate_previous(previous, bundle)
    _register_previous_counts(analysis, store, tracked)
    _, _, next_start = period_bounds(bundle.period)

    t0 = time.monotonic(); recs = advisor(analysis, store, tracked, next_start); lap("advisor", t0)
    _register_rec_counts(analysis, store, recs)

    feedback: list[dict] | None = None
    history: list[dict] = []
    result = ReviewResult(passed=False)
    draft = ""
    rounds = 0
    for rounds in range(1, MAX_ROUNDS + 1):
        t0 = time.monotonic()
        draft = normalize_wording(writer(analysis, store, recs, tracked, customer_label, bundle.period, feedback))
        sources = [d for d in bundle.data if d not in analysis.unavailable]
        draft += "\n\n" + availability_section(analysis.unavailable, sources)
        lap(f"writer_r{rounds}", t0)
        ids = [r for f in analysis.findings for r in f.resource_ids] + [r for x in recs for r in x.resource_ids]
        result = review(draft, recs, store, analysis.unavailable, ids)
        history.append({"round": rounds, "passed": result.passed, "issues": list(result.issues), "draft": draft})
        if result.passed:
            break
        if any(i["route_to"] == "advisor" for i in result.issues):
            recs = advisor(analysis, store, tracked, next_start)
            _register_rec_counts(analysis, store, recs)
        feedback = result.issues

    store.save()
    if result.passed:
        tracker.save(bundle.tenant_id, bundle.period, recs)
    return JobResult(
        tenant_id=bundle.tenant_id, period=bundle.period,
        status="awaiting_approval" if result.passed else "review_failed",
        rounds=rounds, report_markdown=render(draft, store, analysis.unavailable),
        review=result, recommendations=recs, tracked_previous=tracked, analysis=analysis, timings_ms=t,
        review_history=history,
    )
