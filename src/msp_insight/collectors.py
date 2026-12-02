"""Read-only data collection.

Two modes produce the same ``RawBundle`` (dataset name -> raw API response):

* online:  STS AssumeRole into the customer's read-only role, then call AWS APIs.
* offline: load JSON files produced by the existing CloudShell collection script.

In production each ``collect_*`` function is deployed as a Lambda tool behind
AgentCore Gateway; the same functions are imported here for local runs and tests.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import boto3

DATASETS = (
    "ce_cost_by_service",       # Cost Explorer, current + previous month, grouped by SERVICE
    "ce_sp_coverage",           # Savings Plans coverage, current month
    "ce_sp_utilization",        # Savings Plans utilization, current month
    "ce_ri_coverage",           # Reserved Instance coverage (hours), current month
    "ce_sp_recommendation",     # AWS-computed Compute SP purchase recommendation (1y, no upfront, 30-day lookback)
    "ec2_instances",
    "ec2_volumes",
    "ec2_addresses",
    "iam_credential_report",
    "guardduty_detectors",      # detector ids; empty list means GuardDuty is not enabled in the region
    "guardduty_findings",
    "health_events",
)

# Customer-facing explanation per failure type. Raw errors stay in the job record, not in the report.
FRIENDLY_REASONS = (
    ("SubscriptionRequiredException", "需要 AWS Business 或更高级别的支持计划"),
    ("DataUnavailableException", "本期没有可用数据（例如未购买 Savings Plans）"),
    ("ReportInProgress", "IAM 凭证报告仍在生成，本期未取到"),
    ("CredentialReportNotReady", "IAM 凭证报告仍在生成，本期未取到"),
    ("GuardDuty is not enabled", "本区域未启用 GuardDuty"),
    ("no recommendation", "AWS 本期未给出购买建议"),
    ("AccessDenied", "只读角色缺少该项权限"),
)


def friendly_reason(raw: str) -> str:
    for needle, text in FRIENDLY_REASONS:
        if needle in raw:
            return text
    return "数据源调用失败"


@dataclass
class RawBundle:
    tenant_id: str
    period: str  # YYYY-MM
    data: dict[str, Any] = field(default_factory=dict)
    unavailable: dict[str, str] = field(default_factory=dict)  # dataset -> reason
    refs: dict[str, str] = field(default_factory=dict)  # dataset -> raw_ref (s3 uri / file path)

    def put(self, name: str, value: Any, ref: str) -> None:
        self.data[name] = value
        self.refs[name] = ref

    def mark_unavailable(self, name: str, reason: str) -> None:
        self.unavailable[name] = reason


def period_bounds(period: str) -> tuple[str, str, str]:
    """Return (previous_month_start, month_start, next_month_start) as ISO dates."""
    y, m = (int(x) for x in period.split("-"))
    start = date(y, m, 1)
    prev = date(y - 1, 12, 1) if m == 1 else date(y, m - 1, 1)
    nxt = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    return prev.isoformat(), start.isoformat(), nxt.isoformat()


# ---------------------------------------------------------------- sessions

def assume_customer_session(role_arn: str, external_id: str, session_name: str, region: str) -> boto3.Session:
    sts = boto3.client("sts")
    creds = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName=session_name[:64],
        ExternalId=external_id,
        DurationSeconds=900,
    )["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )


# ---------------------------------------------------------------- online collectors

def _paginate(client, op: str, key: str, **kwargs) -> list[Any]:
    out: list[Any] = []
    for page in client.get_paginator(op).paginate(**kwargs):
        out.extend(page.get(key, []))
    return out


def collect_online(session: boto3.Session, tenant_id: str, period: str, billing_session: boto3.Session | None = None,
                   linked_account: str | None = None) -> RawBundle:
    """Collect all datasets.

    ``billing_session``/``linked_account``: when the customer is a linked account under the
    MSP payer, Cost Explorer is called from the payer and filtered by LINKED_ACCOUNT.
    """
    bundle = RawBundle(tenant_id, period)
    prev_start, start, end = period_bounds(period)
    ce = (billing_session or session).client("ce", region_name="us-east-1")
    ce_filter = {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [linked_account]}} if linked_account else None

    def ce_call(name: str, fn, filterable: bool = True, **kw):
        if ce_filter and filterable:
            kw["Filter"] = ce_filter
        try:
            bundle.put(name, fn(**kw), f"api:ce:{name}")
        except Exception as e:  # noqa: BLE001 - record, never invent
            bundle.mark_unavailable(name, f"{type(e).__name__}: {e}")

    ce_call("ce_cost_by_service", ce.get_cost_and_usage,
            TimePeriod={"Start": prev_start, "End": end}, Granularity="MONTHLY",
            Metrics=["UnblendedCost"], GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}])
    ce_call("ce_sp_coverage", ce.get_savings_plans_coverage,
            TimePeriod={"Start": start, "End": end}, Granularity="MONTHLY")
    ce_call("ce_sp_utilization", ce.get_savings_plans_utilization,
            TimePeriod={"Start": start, "End": end}, Granularity="MONTHLY")
    ce_call("ce_ri_coverage", ce.get_reservation_coverage,
            TimePeriod={"Start": start, "End": end}, Granularity="MONTHLY")
    # recommendation is computed by AWS for the calling account scope; linked-account filtering is not applied
    ce_call("ce_sp_recommendation", ce.get_savings_plans_purchase_recommendation, filterable=False,
            SavingsPlansType="COMPUTE_SP", TermInYears="ONE_YEAR", PaymentOption="NO_UPFRONT",
            LookbackPeriodInDays="THIRTY_DAYS")

    ec2 = session.client("ec2")
    for name, op, key in (
        ("ec2_instances", "describe_instances", "Reservations"),
        ("ec2_volumes", "describe_volumes", "Volumes"),
    ):
        try:
            bundle.put(name, _paginate(ec2, op, key), f"api:ec2:{op}:{session.region_name}")
        except Exception as e:  # noqa: BLE001
            bundle.mark_unavailable(name, f"{type(e).__name__}: {e}")
    try:
        bundle.put("ec2_addresses", ec2.describe_addresses().get("Addresses", []),
                   f"api:ec2:describe_addresses:{session.region_name}")
    except Exception as e:  # noqa: BLE001
        bundle.mark_unavailable("ec2_addresses", f"{type(e).__name__}: {e}")

    iam = session.client("iam")
    try:
        # the report is generated asynchronously: poll until COMPLETE (max ~60 s), never use a stale state
        for _ in range(12):
            if iam.generate_credential_report()["State"] == "COMPLETE":
                break
            time.sleep(5)
        rep = iam.get_credential_report()
        bundle.put("iam_credential_report", base64.b64encode(rep["Content"]).decode(), "api:iam:get_credential_report")
    except Exception as e:  # noqa: BLE001 - still declared unavailable rather than guessed
        bundle.mark_unavailable("iam_credential_report", f"{type(e).__name__}: {e}")

    gd = session.client("guardduty")
    try:
        findings: list[Any] = []
        detectors = gd.list_detectors().get("DetectorIds", [])
        bundle.put("guardduty_detectors", detectors, f"api:guardduty:list_detectors:{session.region_name}")
        for det in detectors:
            ids = _paginate(gd, "list_findings", "FindingIds", DetectorId=det,
                            FindingCriteria={"Criterion": {"service.archived": {"Eq": ["false"]}}})
            for i in range(0, len(ids), 50):
                findings.extend(gd.get_findings(DetectorId=det, FindingIds=ids[i:i + 50])["Findings"])
        bundle.put("guardduty_findings", findings, f"api:guardduty:get_findings:{session.region_name}")
    except Exception as e:  # noqa: BLE001
        bundle.mark_unavailable("guardduty_findings", f"{type(e).__name__}: {e}")

    try:
        health = session.client("health", region_name="us-east-1")
        bundle.put("health_events", _paginate(health, "describe_events", "events",
                                              filter={"startTimes": [{"from": start, "to": end}]}),
                   "api:health:describe_events")
    except Exception as e:  # noqa: BLE001 - SubscriptionRequiredException without Business support
        bundle.mark_unavailable("health_events", f"{type(e).__name__}: {e}")
    return bundle


# ---------------------------------------------------------------- offline loader

def load_offline(directory: Path, tenant_id: str, period: str) -> RawBundle:
    """Load ``<dataset>.json`` files. Missing files are marked unavailable, never filled in."""
    bundle = RawBundle(tenant_id, period)
    for name in DATASETS:
        path = directory / f"{name}.json"
        if path.exists():
            bundle.put(name, json.loads(path.read_text()), str(path))
        else:
            bundle.mark_unavailable(name, "not present in offline bundle")
    return bundle
