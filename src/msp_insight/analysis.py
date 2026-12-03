"""Deterministic analysis. No model calls here: every number is computed by code
and registered as Evidence so the report can cite it."""

from __future__ import annotations

import base64
import csv
import io
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from .collectors import RawBundle
from .evidence import Evidence, EvidenceStore

KEY_MAX_AGE_DAYS = 90
LOOKBACK_DAYS = {"SEVEN_DAYS": 7, "THIRTY_DAYS": 30, "SIXTY_DAYS": 60}  # Cost Explorer LookbackPeriodInDays


@dataclass
class Finding:
    finding_id: str
    category: str  # cost | security | resilience
    severity: str  # high | medium | low
    title: str
    resource_ids: list[str]
    evidence_ids: list[str]


@dataclass
class AnalysisResult:
    metrics: dict[str, Evidence] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)


def _src(bundle: RawBundle, name: str) -> dict:
    return {"dataset": name, "ref": bundle.refs.get(name, "")}


# ---------------------------------------------------------------- cost

def analyze_cost(bundle: RawBundle, store: EvidenceStore, out: AnalysisResult, top_n: int = 5) -> None:
    name = "ce_cost_by_service"
    raw = bundle.data.get(name)
    if raw is None:
        out.unavailable[name] = bundle.unavailable.get(name, "missing")
        return
    by_time = raw["ResultsByTime"]
    if len(by_time) < 2:
        out.unavailable["cost_mom"] = "previous month not returned"
    months = []
    for r in by_time:
        services = {g["Keys"][0]: Decimal(g["Metrics"]["UnblendedCost"]["Amount"]) for g in r.get("Groups", [])}
        months.append((r["TimePeriod"]["Start"], services))
    cur_start, cur = months[-1]
    cur_total = sum(cur.values(), Decimal("0"))
    out.metrics["cost_total"] = store.add(
        prefix="ce", metric="cost_total", value=cur_total, unit="USD", source=_src(bundle, name),
        derivation=f"sum(UnblendedCost) over all SERVICE groups for {cur_start}",
        raw_ref=bundle.refs[name], raw=raw)
    if len(months) >= 2:
        _, prev = months[-2]
        prev_total = sum(prev.values(), Decimal("0"))
        out.metrics["cost_total_prev"] = store.add(
            prefix="ce", metric="cost_total_prev", value=prev_total, unit="USD", source=_src(bundle, name),
            derivation="sum(UnblendedCost) over all SERVICE groups for previous month",
            raw_ref=bundle.refs[name], raw=raw)
        if prev_total > 0:
            mom = (cur_total - prev_total) / prev_total * 100
            out.metrics["cost_mom_pct"] = store.add(
                prefix="ce", metric="cost_mom_pct", value=mom, unit="percent", source=_src(bundle, name),
                derivation="(cost_total - cost_total_prev) / cost_total_prev * 100",
                raw_ref=bundle.refs[name], raw=raw)
    for i, (svc, amt) in enumerate(sorted(cur.items(), key=lambda kv: kv[1], reverse=True)[:top_n], 1):
        out.metrics[f"top{i}_service"] = store.add(
            prefix="ce", metric=f"top{i}_service", value=svc, unit="text", source=_src(bundle, name),
            derivation=f"rank {i} SERVICE by UnblendedCost", raw_ref=bundle.refs[name], raw=raw)
        out.metrics[f"top{i}_cost"] = store.add(
            prefix="ce", metric=f"top{i}_cost", value=amt, unit="USD", source=_src(bundle, name),
            derivation=f"UnblendedCost of {svc}", raw_ref=bundle.refs[name], raw=raw)

    # month-over-month movers: the only basis on which the Writer may attribute a cost change to a service
    if len(months) >= 2:
        _, prev = months[-2]
        deltas = {s: cur.get(s, Decimal("0")) - prev.get(s, Decimal("0")) for s in set(cur) | set(prev)}
        name = "ce_cost_by_service"
        for i, (svc, d) in enumerate(sorted(((s, d) for s, d in deltas.items() if d > 0),
                                            key=lambda kv: kv[1], reverse=True)[:3], 1):
            out.metrics[f"mover{i}_service"] = store.add(
                prefix="ce", metric=f"mover{i}_service", value=svc, unit="text", source=_src(bundle, name),
                derivation=f"rank {i} SERVICE by month-over-month cost increase", raw_ref=bundle.refs[name], raw=raw)
            out.metrics[f"mover{i}_delta"] = store.add(
                prefix="ce", metric=f"mover{i}_delta", value=d, unit="USD", source=_src(bundle, name),
                derivation=f"UnblendedCost({svc}, current) - UnblendedCost({svc}, previous)",
                raw_ref=bundle.refs[name], raw=raw)
            out.metrics[f"mover{i}_prev"] = store.add(
                prefix="ce", metric=f"mover{i}_prev", value=prev.get(svc, Decimal("0")), unit="USD",
                source=_src(bundle, name), derivation=f"UnblendedCost({svc}, previous month)",
                raw_ref=bundle.refs[name], raw=raw)

    rec = bundle.data.get("ce_sp_recommendation")
    if rec is None:
        out.unavailable["ce_sp_recommendation"] = bundle.unavailable.get("ce_sp_recommendation", "missing")
    else:
        summ = (rec.get("SavingsPlansPurchaseRecommendation") or {}).get("SavingsPlansPurchaseRecommendationSummary")
        if not summ or not summ.get("EstimatedMonthlySavingsAmount"):
            out.unavailable["ce_sp_recommendation"] = "no recommendation returned"
        else:
            src = _src(bundle, "ce_sp_recommendation")
            basis = "AWS Cost Explorer Compute Savings Plans recommendation, 1-year, no upfront"
            for key, metric, unit in (("EstimatedMonthlySavingsAmount", "sp_rec_monthly_savings", "USD"),
                                      ("HourlyCommitmentToPurchase", "sp_rec_hourly_commitment", "USD"),
                                      ("EstimatedSavingsPercentage", "sp_rec_savings_pct", "percent")):
                if summ.get(key) is not None:
                    out.metrics[metric] = store.add(prefix="sp", metric=metric, value=Decimal(summ[key]), unit=unit,
                                                    source=src, derivation=f"{basis}: {key}",
                                                    raw_ref=bundle.refs["ce_sp_recommendation"], raw=rec)
            # the look-back window is a figure too; the Writer must cite it instead of typing "30"
            lookback = LOOKBACK_DAYS.get((rec.get("SavingsPlansPurchaseRecommendation") or {}).get("LookbackPeriodInDays"))
            if lookback:
                out.metrics["sp_rec_lookback_days"] = store.add(
                    prefix="sp", metric="sp_rec_lookback_days", value=lookback, unit="days", source=src,
                    derivation=f"{basis}: LookbackPeriodInDays", raw_ref=bundle.refs["ce_sp_recommendation"], raw=rec)

    for name, path, metric in (
        ("ce_sp_coverage", ("SavingsPlansCoverages", 0, "Coverage", "CoveragePercentage"), "sp_coverage_pct"),
        ("ce_sp_utilization", ("Total", "Utilization", "UtilizationPercentage"), "sp_utilization_pct"),
        ("ce_ri_coverage", ("Total", "CoverageHours", "CoverageHoursPercentage"), "ri_coverage_pct"),
    ):
        raw = bundle.data.get(name)
        if raw is None:
            out.unavailable[name] = bundle.unavailable.get(name, "missing")
            continue
        try:
            v = raw
            for p in path:
                v = v[p]
        except (KeyError, IndexError, TypeError):
            out.unavailable[name] = "no Savings Plans data in response"
            continue
        out.metrics[metric] = store.add(prefix="sp", metric=metric, value=Decimal(v), unit="percent",
                                        source=_src(bundle, name), derivation="/".join(map(str, path)),
                                        raw_ref=bundle.refs[name], raw=raw)


# ---------------------------------------------------------------- idle resources

def analyze_idle(bundle: RawBundle, store: EvidenceStore, out: AnalysisResult) -> None:
    vols = bundle.data.get("ec2_volumes")
    if vols is None:
        out.unavailable["ec2_volumes"] = bundle.unavailable.get("ec2_volumes", "missing")
    else:
        idle = [v for v in vols if v.get("State") == "available"]
        ev_n = store.add(prefix="ebs", metric="idle_ebs_count", value=len(idle), unit="count",
                         source=_src(bundle, "ec2_volumes"), derivation="count(Volumes where State == 'available')",
                         raw_ref=bundle.refs["ec2_volumes"], raw=vols)
        ev_gb = store.add(prefix="ebs", metric="idle_ebs_gib", value=sum(int(v.get("Size", 0)) for v in idle),
                          unit="count", source=_src(bundle, "ec2_volumes"),
                          derivation="sum(Size) of Volumes where State == 'available'",
                          raw_ref=bundle.refs["ec2_volumes"], raw=vols)
        out.metrics.update(idle_ebs_count=ev_n, idle_ebs_gib=ev_gb)
        if idle:
            out.findings.append(Finding("cost-idle-ebs", "cost", "medium", "Unattached EBS volumes",
                                        [v["VolumeId"] for v in idle], [ev_n.evidence_id, ev_gb.evidence_id]))

    addrs = bundle.data.get("ec2_addresses")
    if addrs is None:
        out.unavailable["ec2_addresses"] = bundle.unavailable.get("ec2_addresses", "missing")
    else:
        idle = [a for a in addrs if not a.get("AssociationId")]
        ev = store.add(prefix="eip", metric="idle_eip_count", value=len(idle), unit="count",
                       source=_src(bundle, "ec2_addresses"), derivation="count(Addresses without AssociationId)",
                       raw_ref=bundle.refs["ec2_addresses"], raw=addrs)
        out.metrics["idle_eip_count"] = ev
        if idle:
            out.findings.append(Finding("cost-idle-eip", "cost", "low", "Unassociated Elastic IPs",
                                        [a.get("AllocationId") or a.get("PublicIp") for a in idle], [ev.evidence_id]))

    res = bundle.data.get("ec2_instances")
    if res is None:
        out.unavailable["ec2_instances"] = bundle.unavailable.get("ec2_instances", "missing")
    else:
        inst = [i for r in res for i in r.get("Instances", [])]
        stopped = [i for i in inst if i.get("State", {}).get("Name") == "stopped"]
        out.metrics["ec2_total"] = store.add(prefix="ec2", metric="ec2_total", value=len(inst), unit="count",
                                             source=_src(bundle, "ec2_instances"), derivation="count(Instances)",
                                             raw_ref=bundle.refs["ec2_instances"], raw=res)
        ev = store.add(prefix="ec2", metric="ec2_stopped", value=len(stopped), unit="count",
                       source=_src(bundle, "ec2_instances"), derivation="count(Instances where State.Name == 'stopped')",
                       raw_ref=bundle.refs["ec2_instances"], raw=res)
        out.metrics["ec2_stopped"] = ev
        if stopped:
            out.findings.append(Finding("cost-stopped-ec2", "cost", "low",
                                        "Stopped EC2 instances (attached EBS still billed)",
                                        [i["InstanceId"] for i in stopped], [ev.evidence_id]))


# ---------------------------------------------------------------- security

def _parse_ts(s: str) -> datetime | None:
    if not s or s in ("N/A", "not_supported", "no_information"):
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def analyze_security(bundle: RawBundle, store: EvidenceStore, out: AnalysisResult,
                     now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    rep = bundle.data.get("iam_credential_report")
    if rep is None:
        out.unavailable["iam_credential_report"] = bundle.unavailable.get("iam_credential_report", "missing")
    else:
        rows = list(csv.DictReader(io.StringIO(base64.b64decode(rep).decode())))
        old_keys, no_mfa = [], []
        root_mfa = None
        for r in rows:
            if r["user"] == "<root_account>":
                root_mfa = r.get("mfa_active") == "true"
            elif r.get("password_enabled") == "true" and r.get("mfa_active") != "true":
                no_mfa.append(r["user"])
            for k in ("1", "2"):
                ts = _parse_ts(r.get(f"access_key_{k}_last_rotated", ""))
                if r.get(f"access_key_{k}_active") == "true" and ts and (now - ts).days > KEY_MAX_AGE_DAYS:
                    old_keys.append(f"{r['user']}:key{k}")
        src = _src(bundle, "iam_credential_report")
        out.metrics["iam_key_max_age_days"] = store.add(
            prefix="iam", metric="iam_key_max_age_days", value=KEY_MAX_AGE_DAYS, unit="days",
            source={"dataset": "policy", "ref": "msp_insight.analysis.KEY_MAX_AGE_DAYS"},
            derivation="MSP policy threshold for access-key rotation", raw_ref="config", raw=KEY_MAX_AGE_DAYS)
        ev_k = store.add(prefix="iam", metric="iam_old_keys", value=len(old_keys), unit="count", source=src,
                         derivation=f"active access keys last rotated > {KEY_MAX_AGE_DAYS} days before {now.date()}",
                         raw_ref=bundle.refs["iam_credential_report"], raw=rep)
        ev_m = store.add(prefix="iam", metric="iam_console_no_mfa", value=len(no_mfa), unit="count", source=src,
                         derivation="IAM users with password_enabled and not mfa_active",
                         raw_ref=bundle.refs["iam_credential_report"], raw=rep)
        out.metrics.update(iam_old_keys=ev_k, iam_console_no_mfa=ev_m)
        if old_keys:
            out.findings.append(Finding("sec-old-keys", "security", "medium",
                                        f"Access keys older than {KEY_MAX_AGE_DAYS} days", old_keys, [ev_k.evidence_id]))
        if no_mfa:
            out.findings.append(Finding("sec-no-mfa", "security", "high", "Console users without MFA",
                                        no_mfa, [ev_m.evidence_id]))
        if root_mfa is False:
            ev_r = store.add(prefix="iam", metric="root_mfa", value="disabled", unit="text", source=src,
                             derivation="<root_account>.mfa_active == false",
                             raw_ref=bundle.refs["iam_credential_report"], raw=rep)
            out.findings.append(Finding("sec-root-mfa", "security", "high", "Root account MFA disabled",
                                        ["<root_account>"], [ev_r.evidence_id]))

    gd = bundle.data.get("guardduty_findings")
    detectors = bundle.data.get("guardduty_detectors")
    if detectors is not None and len(detectors) == 0:
        # zero findings would be misleading: nothing is being watched
        ev = store.add(prefix="gd", metric="guardduty_detectors", value=0, unit="count",
                       source=_src(bundle, "guardduty_detectors"), derivation="count(DetectorIds)",
                       raw_ref=bundle.refs["guardduty_detectors"], raw=detectors)
        out.metrics["guardduty_detectors"] = ev
        out.findings.append(Finding("sec-gd-disabled", "security", "medium", "GuardDuty is not enabled",
                                    ["guardduty"], [ev.evidence_id]))
        out.unavailable["guardduty_findings"] = "GuardDuty is not enabled"
    elif gd is None:
        out.unavailable["guardduty_findings"] = bundle.unavailable.get("guardduty_findings", "missing")
    else:
        buckets = {"high": [], "medium": [], "low": []}
        for f in gd:
            s = float(f.get("Severity", 0))
            buckets["high" if s >= 7 else "medium" if s >= 4 else "low"].append(f.get("Id", "?"))
        for sev, ids in buckets.items():
            ev = store.add(prefix="gd", metric=f"guardduty_{sev}", value=len(ids), unit="count",
                           source=_src(bundle, "guardduty_findings"),
                           derivation=f"count(findings) with severity band {sev} (high>=7, medium>=4)",
                           raw_ref=bundle.refs["guardduty_findings"], raw=gd)
            out.metrics[f"guardduty_{sev}"] = ev
            if ids and sev != "low":
                out.findings.append(Finding(f"sec-gd-{sev}", "security", sev,
                                            f"GuardDuty {sev}-severity findings", ids, [ev.evidence_id]))

    if "health_events" not in bundle.data:
        out.unavailable["health_events"] = bundle.unavailable.get("health_events", "missing")


def analyze(bundle: RawBundle, store: EvidenceStore, now: datetime | None = None) -> AnalysisResult:
    out = AnalysisResult()
    analyze_cost(bundle, store, out)
    analyze_idle(bundle, store, out)
    analyze_security(bundle, store, out, now=now)
    for k, v in bundle.unavailable.items():
        out.unavailable.setdefault(k, v)
    return out
