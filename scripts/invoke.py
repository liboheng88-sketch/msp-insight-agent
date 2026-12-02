"""Invoke the deployed AgentCore Runtime for one tenant and period.

Usage: python scripts/invoke.py <runtime-arn> <tenant_id> <period> [out.json]
"""

import json
import os
import sys
import time
import uuid

import boto3
from botocore.config import Config


def main() -> None:
    arn, tenant, period = sys.argv[1:4]
    # the `aws login` credential provider refreshes through a regional sign-in client
    os.environ.setdefault("AWS_DEFAULT_REGION", arn.split(":")[3])
    out_path = sys.argv[4] if len(sys.argv) > 4 else "invoke_out.json"
    client = boto3.client("bedrock-agentcore", region_name=arn.split(":")[3],
                          config=Config(read_timeout=900, connect_timeout=10,
                                        retries={"max_attempts": 5, "mode": "standard"}))
    session_id = f"msp-insight-{tenant}-{period}-{uuid.uuid4().hex}"  # >= 33 chars
    t0 = time.monotonic()
    resp = client.invoke_agent_runtime(
        agentRuntimeArn=arn, runtimeSessionId=session_id, contentType="application/json",
        accept="application/json", payload=json.dumps({"tenant_id": tenant, "period": period}).encode())
    body = resp["response"].read().decode()
    elapsed = round(time.monotonic() - t0, 1)
    with open(out_path, "w") as f:
        f.write(body)
    try:
        d = json.loads(body)
    except json.JSONDecodeError:
        print(f"elapsed={elapsed}s non-JSON response:\n{body[:3000]}")
        return
    summary = {k: d.get(k) for k in ("status", "rounds", "timings_ms", "review_history", "unavailable",
                                      "report_uri", "evidence_uri", "detail")}
    summary["recommendations"] = len(d.get("recommendations") or [])
    summary["elapsed_s"] = elapsed
    print(json.dumps(summary, ensure_ascii=False, indent=1)[:4000])


if __name__ == "__main__":
    main()
