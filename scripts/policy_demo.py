"""Demo for the video: the same Gateway allows read tools and denies a write tool (AgentCore Policy, ENFORCE).

Usage: python scripts/policy_demo.py <gateway-mcp-url> [tenant_id] [period]
"""

import os
import sys
import time

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
from msp_insight.gateway_client import GatewayError, call_tool  # noqa: E402

url = sys.argv[1]
tenant = sys.argv[2] if len(sys.argv) > 2 else "demo-a"
period = sys.argv[3] if len(sys.argv) > 3 else "2026-11"
region = url.split(".")[3] if ".gateway.bedrock-agentcore." in url else "us-east-1"

for tool, args in (("list_compute", {"tenant_id": tenant, "period": period}),
                   ("delete_unattached_volume", {"tenant_id": tenant, "volume_id": "vol-demo"})):
    t0 = time.monotonic()
    try:
        out = call_tool(url, tool, args, region)
        sizes = {k: len(v) for k, v in out.get("data", {}).items()}
        print(f"ALLOWED  {tool:26s} {time.monotonic() - t0:4.1f}s  {sizes or out}")
    except GatewayError as e:
        print(f"DENIED   {tool:26s} {time.monotonic() - t0:4.1f}s  {e}")
