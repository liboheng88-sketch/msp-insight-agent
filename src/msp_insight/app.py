"""AgentCore Runtime entrypoint.

Payload: {"tenant_id": "demo-a", "period": "YYYY-MM"}
Tenant configuration lives in SSM Parameter Store, never in the payload:
  /msp-insight/tenants/<tenant_id>  (String, JSON)
      {"label": "...", "role_arn": "...", "region": "us-east-1", "linked_account": null}
  /msp-insight/tenants/<tenant_id>/external-id  (SecureString)
Outputs (report, evidence, job summary) go to s3://$MSP_BUCKET/{reports,evidence,jobs}/<tenant>/<period>/.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict
from pathlib import Path

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp

from .collectors import assume_customer_session, collect_online
from .pipeline import run_report
from .tracking import AgentCoreMemoryTracker, LocalTracker

app = BedrockAgentCoreApp()
REGION = os.environ.get("AWS_REGION", "us-east-1")
TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def load_tenant(tenant_id: str) -> tuple[dict, str]:
    ssm = boto3.client("ssm", region_name=REGION)
    cfg = json.loads(ssm.get_parameter(Name=f"/msp-insight/tenants/{tenant_id}")["Parameter"]["Value"])
    ext = ssm.get_parameter(Name=f"/msp-insight/tenants/{tenant_id}/external-id",
                            WithDecryption=True)["Parameter"]["Value"]
    return cfg, ext


def upload(bucket: str, key: str, body: str, content_type: str) -> str:
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=bucket, Key=key, Body=body.encode(), ContentType=content_type, ServerSideEncryption="AES256")
    return f"s3://{bucket}/{key}"


@app.entrypoint
def invoke(payload: dict) -> dict:
    tenant_id, period = payload.get("tenant_id", ""), payload.get("period", "")
    if not TENANT_RE.match(tenant_id) or not PERIOD_RE.match(period):
        return {"status": "bad_request", "detail": "tenant_id or period invalid"}
    cfg, external_id = load_tenant(tenant_id)
    session = assume_customer_session(cfg["role_arn"], external_id, f"msp-insight-{tenant_id}",
                                      cfg.get("region", REGION))
    bundle = collect_online(session, tenant_id, period, linked_account=cfg.get("linked_account"))

    memory_id = os.environ.get("MSP_MEMORY_ID")
    work = Path(tempfile.mkdtemp(prefix="msp-insight-"))
    tracker = AgentCoreMemoryTracker(memory_id, REGION) if memory_id else LocalTracker(work)
    job = run_report(bundle, tracker, cfg.get("label", tenant_id), work)

    out = {
        "tenant_id": job.tenant_id, "period": job.period, "status": job.status, "rounds": job.rounds,
        "issues": job.review.issues, "review_history": job.review_history, "timings_ms": job.timings_ms,
        "recommendations": [asdict(r) for r in job.recommendations],
        "tracked_previous": job.tracked_previous,
        "unavailable": job.analysis.unavailable,
    }
    bucket = os.environ.get("MSP_BUCKET")
    if bucket:
        base = f"{tenant_id}/{period}"
        out["report_uri"] = upload(bucket, f"reports/{base}/report.md", job.report_markdown, "text/markdown")
        ev_path = work / "evidence" / tenant_id / period / "evidence.json"
        if ev_path.exists():
            out["evidence_uri"] = upload(bucket, f"evidence/{base}/evidence.json", ev_path.read_text(),
                                         "application/json")
        upload(bucket, f"jobs/{base}/job.json", json.dumps(out, ensure_ascii=False, indent=1), "application/json")
    else:
        out["report_markdown"] = job.report_markdown
    return out


if __name__ == "__main__":
    app.run()
