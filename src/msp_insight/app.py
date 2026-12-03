"""AgentCore Runtime entrypoint.

Payload: {"tenant_id": "demo-a", "period": "YYYY-MM"}
Collection goes through AgentCore Gateway (MCP, SigV4) when MSP_GATEWAY_URL is set, so that
AgentCore Policy authorizes every read; otherwise the Runtime reads the customer account directly.
Outputs go to s3://$MSP_BUCKET/:
  reports/<tenant>/<period>/report.md   rendered customer report
  reports/<tenant>/<period>/draft.md    final draft with [[ev:...]] tokens (web console links figures to evidence)
  evidence/<tenant>/<period>/evidence.json
  jobs/<tenant>/<period>/job.json       status, timings, review history (with drafts), recommendations
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp

from .collectors import assume_customer_session, collect_online
from .pipeline import run_report
from .tenants import load_tenant
from .tracking import AgentCoreMemoryTracker, LocalTracker

app = BedrockAgentCoreApp()
REGION = os.environ.get("AWS_REGION", "us-east-1")
TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def upload(bucket: str, key: str, body: str, content_type: str) -> str:
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=bucket, Key=key, Body=body.encode(), ContentType=content_type, ServerSideEncryption="AES256")
    return f"s3://{bucket}/{key}"


def collect(tenant_id: str, period: str):
    if os.environ.get("MSP_GATEWAY_URL"):
        from .gateway_client import collect_via_gateway
        return collect_via_gateway(tenant_id, period), "gateway"
    cfg, external_id = load_tenant(tenant_id)
    session = assume_customer_session(cfg["role_arn"], external_id, f"msp-insight-{tenant_id}",
                                      cfg.get("region", REGION))
    return collect_online(session, tenant_id, period, linked_account=cfg.get("linked_account")), "direct"


@app.entrypoint
def invoke(payload: dict) -> dict:
    tenant_id, period = payload.get("tenant_id", ""), payload.get("period", "")
    if not TENANT_RE.match(tenant_id) or not PERIOD_RE.match(period):
        return {"status": "bad_request", "detail": "tenant_id or period invalid"}
    t0, started_at = time.monotonic(), _now()
    cfg, _ = load_tenant(tenant_id)
    bundle, mode = collect(tenant_id, period)

    memory_id = os.environ.get("MSP_MEMORY_ID")
    work = Path(tempfile.mkdtemp(prefix="msp-insight-"))
    tracker = AgentCoreMemoryTracker(memory_id, REGION) if memory_id else LocalTracker(work)
    job = run_report(bundle, tracker, cfg.get("label", tenant_id), work)

    record = {
        "tenant_id": job.tenant_id, "period": job.period, "status": job.status, "rounds": job.rounds,
        # whole run including collection, so the console shows the same figure however the run was started
        "started_at": started_at, "finished_at": _now(), "elapsed_s": round(time.monotonic() - t0, 1),
        "collection_mode": mode, "issues": job.review.issues, "review_history": job.review_history,
        "timings_ms": job.timings_ms, "recommendations": [asdict(r) for r in job.recommendations],
        "tracked_previous": job.tracked_previous, "unavailable": job.analysis.unavailable,
    }
    out = {**record, "review_history": [{k: v for k, v in h.items() if k != "draft"} for h in job.review_history]}
    bucket = os.environ.get("MSP_BUCKET")
    if bucket:
        base = f"{tenant_id}/{period}"
        out["report_uri"] = upload(bucket, f"reports/{base}/report.md", job.report_markdown, "text/markdown")
        if job.review_history:
            upload(bucket, f"reports/{base}/draft.md", job.review_history[-1]["draft"], "text/markdown")
        ev_path = work / "evidence" / tenant_id / period / "evidence.json"
        if ev_path.exists():
            out["evidence_uri"] = upload(bucket, f"evidence/{base}/evidence.json", ev_path.read_text(),
                                         "application/json")
        upload(bucket, f"jobs/{base}/job.json", json.dumps(record, ensure_ascii=False, indent=1), "application/json")
    else:
        out["report_markdown"] = job.report_markdown
    return out


if __name__ == "__main__":
    app.run()
