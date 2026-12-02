"""AgentCore Runtime entrypoint.

Payload: {"tenant_id": "...", "period": "YYYY-MM", "mode": "online"|"offline", ...}
Tenant configuration (role ARN, ExternalId secret, billing mode) is loaded from
DynamoDB in the deployed stack; this entrypoint accepts it inline for the skeleton.
"""

from __future__ import annotations

import os
from pathlib import Path

from bedrock_agentcore.runtime import BedrockAgentCoreApp

from .collectors import assume_customer_session, collect_online, load_offline
from .pipeline import run_report
from .tracking import AgentCoreMemoryTracker, LocalTracker

app = BedrockAgentCoreApp()


@app.entrypoint
def invoke(payload: dict) -> dict:
    tenant_id = payload["tenant_id"]
    period = payload["period"]
    region = os.environ.get("AWS_REGION", "us-east-1")
    if payload.get("mode") == "offline":
        bundle = load_offline(Path(payload["offline_dir"]), tenant_id, period)
    else:
        session = assume_customer_session(payload["role_arn"], payload["external_id"],
                                          f"msp-insight-{tenant_id}", payload.get("region", region))
        bundle = collect_online(session, tenant_id, period, linked_account=payload.get("linked_account"))
    memory_id = os.environ.get("MSP_MEMORY_ID")
    tracker = AgentCoreMemoryTracker(memory_id, region) if memory_id else LocalTracker(Path("/tmp/msp-insight"))
    job = run_report(bundle, tracker, payload.get("customer_label", tenant_id))
    return {
        "tenant_id": job.tenant_id, "period": job.period, "status": job.status, "rounds": job.rounds,
        "issues": job.review.issues, "timings_ms": job.timings_ms,
        "recommendations": [r.__dict__ for r in job.recommendations],
        "tracked_previous": job.tracked_previous, "report_markdown": job.report_markdown,
    }


if __name__ == "__main__":
    app.run()
