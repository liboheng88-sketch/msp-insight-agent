"""Offline tests: deterministic analysis, reviewer rules, tracking, and the
pipeline loop with stubbed agents (no AWS or model calls)."""

import base64
from datetime import datetime, timezone
from decimal import Decimal

from msp_insight.analysis import analyze
from msp_insight.collectors import RawBundle, period_bounds
from msp_insight.evidence import EvidenceStore
from msp_insight.pipeline import run_report
from msp_insight.review import Recommendation, review
from msp_insight.tracking import LocalTracker, evaluate_previous

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)


def ce_month(start, end, groups):
    return {"TimePeriod": {"Start": start, "End": end},
            "Groups": [{"Keys": [k], "Metrics": {"UnblendedCost": {"Amount": v, "Unit": "USD"}}} for k, v in groups]}


def make_bundle(period="2026-11", volumes=None):
    b = RawBundle("demo-a", period)
    b.put("ce_cost_by_service", {"ResultsByTime": [
        ce_month("2026-10-01", "2026-11-01", [("Amazon EC2", "100.00"), ("Amazon S3", "20.00")]),
        ce_month("2026-11-01", "2026-12-01", [("Amazon EC2", "110.00"), ("Amazon S3", "22.005"), ("AWS Lambda", "1")]),
    ]}, "fixture:ce")
    b.put("ce_sp_coverage", {"SavingsPlansCoverages": [{"Coverage": {"CoveragePercentage": "61.234"}}]}, "fixture:spc")
    b.mark_unavailable("ce_sp_utilization", "no Savings Plans")
    b.put("ec2_volumes", volumes if volumes is not None else [
        {"VolumeId": "vol-0aaa1111", "State": "available", "Size": 100},
        {"VolumeId": "vol-0bbb2222", "State": "in-use", "Size": 50},
    ], "fixture:vol")
    b.put("ec2_addresses", [{"AllocationId": "eipalloc-0ccc3333", "PublicIp": "203.0.113.10"}], "fixture:eip")
    b.put("ec2_instances", [{"Instances": [{"InstanceId": "i-0ddd4444", "State": {"Name": "stopped"}}]}], "fixture:ec2")
    csv_text = (
        "user,password_enabled,mfa_active,access_key_1_active,access_key_1_last_rotated,"
        "access_key_2_active,access_key_2_last_rotated\n"
        "<root_account>,not_supported,true,false,N/A,false,N/A\n"
        "alice,true,false,true,2026-01-01T00:00:00+00:00,false,N/A\n"
        "bob,false,false,true,2026-11-20T00:00:00+00:00,false,N/A\n"
    )
    b.put("iam_credential_report", base64.b64encode(csv_text.encode()).decode(), "fixture:iam")
    b.put("guardduty_findings", [{"Id": "f1", "Severity": 8.0}, {"Id": "f2", "Severity": 2.0}], "fixture:gd")
    b.mark_unavailable("health_events", "SubscriptionRequiredException")
    return b


def test_period_bounds():
    assert period_bounds("2026-01") == ("2025-12-01", "2026-01-01", "2026-02-01")
    assert period_bounds("2026-12") == ("2026-11-01", "2026-12-01", "2027-01-01")


def test_cost_and_rounding():
    b = make_bundle()
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    assert Decimal(a.metrics["cost_total"].value) == Decimal("133.005")
    assert a.metrics["cost_total"].display() == "$133.01"
    assert a.metrics["cost_total_prev"].display() == "$120.00"
    assert a.metrics["cost_mom_pct"].display() == "10.8%"
    assert a.metrics["top1_service"].value == "Amazon EC2"
    assert a.metrics["sp_coverage_pct"].display() == "61.2%"
    assert "ce_sp_utilization" in a.unavailable and "health_events" in a.unavailable


def test_idle_and_security_findings():
    a = analyze(make_bundle(), EvidenceStore("demo-a", "2026-11"), now=NOW)
    ids = {f.finding_id: f for f in a.findings}
    assert ids["cost-idle-ebs"].resource_ids == ["vol-0aaa1111"]
    assert ids["cost-idle-eip"].resource_ids == ["eipalloc-0ccc3333"]
    assert ids["sec-no-mfa"].resource_ids == ["alice"]
    assert ids["sec-old-keys"].resource_ids == ["alice:key1"]      # bob's key is 12 days old
    assert ids["sec-gd-high"].resource_ids == ["f1"]
    assert "sec-root-mfa" not in ids


def test_reviewer_rejects_typed_numbers_and_internal_terms():
    b = make_bundle()
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    ev = a.metrics["cost_total"].evidence_id
    ok = f"## 1 本月概览\n本月费用为 [[ev:{ev}]]，周期 2026-11，卷 vol-0aaa1111。"
    assert review(ok, [], store, {}).passed
    bad = "本月费用约为 133 美元，本次审查发现问题。[[ev:ev-unknown-0001]]"
    rules = {i["rule"] for i in review(bad, [], store, {"x": "y"}).issues}
    assert rules == {"R1", "R2", "R5", "R6"}


def test_reviewer_requires_actionable_recommendations():
    store = EvidenceStore("demo-a", "2026-11")
    r = Recommendation("Delete idle volume", [], "", "2026-12-31", "P2", ["ev-missing"])
    rules = [i["rule"] for i in review("ok", [r], store, {}).issues]
    assert rules.count("R8") == 2


def test_tracking_status_from_inventory():
    prev = [{"title": "Delete idle volume", "resource_ids": ["vol-0aaa1111"]},
            {"title": "Release EIP", "resource_ids": ["eipalloc-0ccc3333"]},
            {"title": "Enable MFA", "resource_ids": ["alice"]}]
    b = make_bundle(volumes=[])  # volume was deleted
    st = {p["title"]: p["status"] for p in evaluate_previous(prev, b)}
    assert st == {"Delete idle volume": "done", "Release EIP": "open", "Enable MFA": "manual"}
    sp = [{"title": "Purchase a Compute Savings Plan", "resource_ids": ["i-0ddd4444"], "action_type": "purchase"}]
    assert evaluate_previous(sp, b)[0]["status"] == "manual"  # instances still existing says nothing about SP
    two = [{"title": "Delete idle volumes", "resource_ids": ["vol-0aaa1111", "vol-0bbb2222"]}]
    b2 = make_bundle(volumes=[{"VolumeId": "vol-0bbb2222", "State": "available", "Size": 1}])
    r = evaluate_previous(two, b2)[0]
    assert r["status"] == "partially_done" and r["resolved_resource_ids"] == ["vol-0aaa1111"]


def test_pipeline_retries_writer_until_review_passes(tmp_path):
    calls = {"writer": 0}

    def advisor(analysis, store, tracked, end):
        f = next(f for f in analysis.findings if f.finding_id == "cost-idle-ebs")
        return [Recommendation("Delete unattached volume after confirmation", f.resource_ids, "customer",
                               "2026-12-15", "P2", f.evidence_ids)]

    def writer(analysis, store, recs, tracked, label, period, feedback):
        calls["writer"] += 1
        if feedback is None:
            return "本月费用约 133 美元。"  # first draft types a number -> R1
        return f"## 本月概览\n本月费用为 [[ev:{analysis.metrics['cost_total'].evidence_id}]]。"

    tracker = LocalTracker(tmp_path)
    job = run_report(make_bundle(), tracker, "Demo A", tmp_path, advisor=advisor, writer=writer)
    assert job.status == "awaiting_approval" and job.rounds == 2 and calls["writer"] == 2
    assert [h["passed"] for h in job.review_history] == [False, True]
    assert job.review_history[0]["issues"][0]["rule"] == "R1"
    assert "$133.01" in job.report_markdown and "数据来源与可用性" in job.report_markdown
    assert "SubscriptionRequiredException" not in job.report_markdown  # raw errors stay out of the report
    assert "需要 AWS Business 或更高级别的支持计划" in job.report_markdown
    assert (tmp_path / "evidence" / "demo-a" / "2026-11" / "evidence.json").exists()
    # next month sees last month's recommendation and marks it done once the volume is gone
    nxt = make_bundle(period="2026-12", volumes=[])
    prev = tracker.load("demo-a", "2026-12")
    assert evaluate_previous(prev, nxt)[0]["status"] == "done"


def test_movers_and_sp_recommendation():
    b = make_bundle()
    b.put("ce_sp_recommendation", {"SavingsPlansPurchaseRecommendation": {"SavingsPlansPurchaseRecommendationSummary": {
        "EstimatedMonthlySavingsAmount": "42.5", "HourlyCommitmentToPurchase": "0.25",
        "EstimatedSavingsPercentage": "18.04"}}}, "fixture:rec")
    a = analyze(b, EvidenceStore("demo-a", "2026-11"), now=NOW)
    assert a.metrics["mover1_service"].value == "Amazon EC2"       # +10.00 beats S3 +2.005 and Lambda +1
    assert a.metrics["mover1_delta"].display() == "$10.00"
    assert a.metrics["mover3_service"].value == "AWS Lambda"        # new service counts as an increase
    assert a.metrics["sp_rec_monthly_savings"].display() == "$42.50"
    assert a.metrics["sp_rec_savings_pct"].display() == "18.0%"


def test_guardduty_disabled_is_not_reported_as_zero_findings():
    b = make_bundle()
    b.put("guardduty_detectors", [], "fixture:det")
    b.put("guardduty_findings", [], "fixture:gd")
    a = analyze(b, EvidenceStore("demo-a", "2026-11"), now=NOW)
    assert "guardduty_high" not in a.metrics
    assert a.unavailable["guardduty_findings"] == "GuardDuty is not enabled"
    assert any(f.finding_id == "sec-gd-disabled" for f in a.findings)


def test_r9_rejects_unsupported_claims():
    b = make_bundle()
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    total = a.metrics["cost_total"].evidence_id
    mover = a.metrics["mover1_delta"].evidence_id
    bad = (f"本月费用 [[ev:{total}]]，主要由 QuickSight 异常支出驱动，可能原因是席位扩增。\n\n"
           f"所有费用均以全额按需价格计费，购买 Savings Plans 可节省费用。")
    rules = [i["detail"].split(":")[0] for i in review(bad, [], store, {}).issues if i["rule"] == "R9"]
    assert set(rules) == {"causal claim needs a month-over-month mover token",
                          "anomaly claim needs anomaly-detection evidence", "speculative cause",
                          "pricing-model claim needs both SP and RI coverage", "savings claim needs evidence"}
    ok = f"本月费用 [[ev:{total}]]，增幅最大的服务较上月增加 [[ev:{mover}]]，主要由该服务驱动。"
    assert review(ok, [], store, {}).passed


def test_r1_allows_labels_ranks_and_evidence_text_with_digits():
    b = make_bundle()
    b.data["ce_cost_by_service"]["ResultsByTime"][1]["Groups"].append(
        {"Keys": ["Claude Sonnet 4.6 (Amazon Bedrock Edition)"], "Metrics": {"UnblendedCost": {"Amount": "5"}}})
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    top1 = a.metrics["top1_cost"].evidence_id
    days = a.metrics["iam_key_max_age_days"].evidence_id
    draft = (
        "#### 建议 1：启用 MFA\n\n"
        "| 排名 | 服务 | 费用 |\n|---|---|---|\n"
        f"| 1 | Amazon EC2 | [[ev:{top1}]] |\n\n"
        "Claude Sonnet 4.6 (Amazon Bedrock Edition) 本月有用量。\n\n"
        f"### 4.2 访问密钥超过 [[ev:{days}]] 天未轮换\n\n"
        "GuardDuty 提供异常行为检测，本区域尚未启用。"
    )
    res = review(draft, [], store, {})
    assert res.passed, res.issues
    assert review("本月费用 133 美元。", [], store, {}).issues[0]["rule"] == "R1"


def test_r9_judges_heading_with_its_body():
    b = make_bundle()
    b.put("ce_sp_recommendation", {"SavingsPlansPurchaseRecommendation": {"SavingsPlansPurchaseRecommendationSummary": {
        "EstimatedMonthlySavingsAmount": "42.5"}}}, "fixture:rec")
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    sav = a.metrics["sp_rec_monthly_savings"].evidence_id
    good = f"#### 建议 2：购买 Compute Savings Plan 以节省费用\n\n预计每月可节省 [[ev:{sav}]]。"
    assert review(good, [], store, {}).passed
    bad = "#### 建议 2：购买 Compute Savings Plan 以节省费用\n\n请在控制台查看推荐。"
    assert review(bad, [], store, {}).issues[0]["rule"] == "R9"


def test_r10_and_raw_errors():
    from msp_insight.pipeline import _register_rec_counts
    b = make_bundle()
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    _register_rec_counts(a, store, [Recommendation("x", ["vol-0aaa1111"], "customer", "2026-12-15", "P1", [])])
    wrong = a.metrics["iam_console_no_mfa"].evidence_id
    right = a.metrics["rec_total"].evidence_id
    assert review(f"本月共提出 [[ev:{wrong}]] 项安全类建议。", [], store, {}).issues[0]["rule"] == "R10"
    assert review(f"本月共提出 [[ev:{right}]] 项建议。", [], store, {}).passed
    assert review("利用率数据不可用（接口返回 DataUnavailableException）。", [], store, {}).issues[0]["rule"] == "R6"


def test_chinese_dates_and_savings_plans_name_are_not_claims():
    store = EvidenceStore("demo-a", "2026-11")
    analyze(make_bundle(), store, now=NOW)
    assert review("2026 年 11 月报告。\n\n### 2.4 节省计划与预留实例覆盖率\n\n见下表。", [], store, {}).passed


def test_r11_rejects_tokens_used_as_citations():
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(make_bundle(), store, now=NOW)
    t = a.metrics["iam_console_no_mfa"].evidence_id
    for bad in (f"[[ev:{t}]] 确认，上述控制台用户仍未注册 MFA 设备。",
                f"| 4 | 启用 GuardDuty | P2 | 2026-11-15 | 待确认 | [[ev:{t}]] 确认检测器仍未启用 |",
                f"[[ev:{t}]] 和 [[ev:{t}]] 显示覆盖率仍为零。",
                f"[[ev:{t}]] confirms that MFA is still missing."):
        assert "R11" in [i["rule"] for i in review(bad, [], store, {}).issues], bad
    assert review(f"共有 [[ev:{t}]] 名控制台用户未启用 MFA。", [], store, {}).passed


def test_last_period_counts_are_evidence_and_r10_checks_them():
    from msp_insight.pipeline import _register_previous_counts, _register_rec_counts
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(make_bundle(), store, now=NOW)
    tracked = [{"title": "Delete volumes", "status": "partially_done"}, {"title": "Enable MFA", "status": "manual"},
               {"title": "Enable GuardDuty", "status": "manual"}]
    _register_previous_counts(a, store, tracked)
    _register_rec_counts(a, store, [Recommendation("x", ["vol-0aaa1111"], "customer", "2026-12-15", "P1", [])])
    m = {k: (a.metrics[k].evidence_id, a.metrics[k].value) for k in a.metrics if k.startswith("prev_rec_")}
    assert {k: v for k, (_, v) in m.items()} == {"prev_rec_total": "3", "prev_rec_done": "0",
                                                 "prev_rec_partially_done": "1", "prev_rec_open": "0",
                                                 "prev_rec_manual": "2"}
    prev, cur = m["prev_rec_total"][0], a.metrics["rec_total"].evidence_id
    assert review(f"上期共提出 [[ev:{prev}]] 条建议，其中 [[ev:{m['prev_rec_partially_done'][0]}]] 条已部分完成。",
                  [], store, {}).passed
    assert review(f"上期共提出 [[ev:{cur}]] 条建议。", [], store, {}).issues[0]["rule"] == "R10"
    assert review(f"本期共提出 [[ev:{prev}]] 条建议。", [], store, {}).issues[0]["rule"] == "R10"
    empty = EvidenceStore("demo-a", "2026-11")
    a2 = analyze(make_bundle(), empty, now=NOW)
    _register_previous_counts(a2, empty, [])
    assert not any(k.startswith("prev_rec_") for k in a2.metrics)


def test_sp_recommendation_lookback_is_evidence():
    b = make_bundle()
    b.put("ce_sp_recommendation", {"SavingsPlansPurchaseRecommendation": {
        "LookbackPeriodInDays": "THIRTY_DAYS", "SavingsPlansPurchaseRecommendationSummary": {
            "EstimatedMonthlySavingsAmount": "42.5", "HourlyCommitmentToPurchase": "0.25"}}}, "fixture:rec")
    store = EvidenceStore("demo-a", "2026-11")
    a = analyze(b, store, now=NOW)
    lb = a.metrics["sp_rec_lookback_days"]
    assert (lb.display(), lb.unit) == ("30", "days")
    assert review(f"该推荐基于近 [[ev:{lb.evidence_id}]] 天的用量。", [], store, {}).passed
    assert review("该推荐基于近 30 天的用量。", [], store, {}).issues[0]["rule"] == "R1"
