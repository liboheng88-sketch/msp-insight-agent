"""Minimal MCP client for AgentCore Gateway with AWS_IAM (SigV4) inbound auth.

Sends JSON-RPC ``tools/call`` over Streamable HTTP and accepts either a JSON body or an
SSE stream. Used by the Runtime so that every customer-data read goes through the Gateway,
where AgentCore Policy authorizes it.
"""

from __future__ import annotations

import json
import os
import uuid

import boto3
import urllib3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from .collectors import READ_TOOLS, RawBundle

TARGET = "CollectorTarget"
_http = urllib3.PoolManager(retries=urllib3.Retry(total=3, backoff_factor=1.0, status_forcelist=[502, 503, 504]))


class GatewayError(RuntimeError):
    pass


def call_tool(url: str, tool: str, arguments: dict, region: str, timeout: float = 120.0) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "tools/call",
                       "params": {"name": f"{TARGET}___{tool}", "arguments": arguments}})
    req = AWSRequest(method="POST", url=url, data=body,
                     headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), "bedrock-agentcore", region).add_auth(req)
    resp = _http.request("POST", url, body=body.encode(), headers=dict(req.headers), timeout=timeout)
    text = resp.data.decode()
    if resp.status >= 400:
        raise GatewayError(f"HTTP {resp.status}: {text[:300]}")
    msg = _parse(text, resp.headers.get("Content-Type", ""))
    if "error" in msg:
        raise GatewayError(f"JSON-RPC error: {msg['error']}")
    result = msg.get("result", {})
    content = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    if result.get("isError"):
        raise GatewayError(f"tool error: {content[:300]}")
    return json.loads(content) if content else {}


def _parse(text: str, content_type: str) -> dict:
    if "text/event-stream" in content_type:
        last = {}
        for line in text.splitlines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    last = json.loads(data)
        return last
    return json.loads(text)


def collect_via_gateway(tenant_id: str, period: str, url: str | None = None, region: str | None = None) -> RawBundle:
    url = url or os.environ["MSP_GATEWAY_URL"]
    region = region or os.environ.get("AWS_REGION", "us-east-1")
    bundle = RawBundle(tenant_id, period)
    for tool in READ_TOOLS:
        try:
            out = call_tool(url, tool, {"tenant_id": tenant_id, "period": period}, region)
        except GatewayError as e:
            for ds in _datasets_of(tool):
                bundle.mark_unavailable(ds, f"GatewayError: {e}")
            continue
        if "error" in out:
            for ds in _datasets_of(tool):
                bundle.mark_unavailable(ds, f"ToolError: {out['error']}")
            continue
        for k, v in out.get("data", {}).items():
            bundle.put(k, v, out.get("refs", {}).get(k, f"gateway:{TARGET}___{tool}"))
        for k, v in out.get("unavailable", {}).items():
            bundle.mark_unavailable(k, v)
    return bundle


_TOOL_DATASETS = {
    "get_cost_by_service": ("ce_cost_by_service",),
    "get_sp_ri_coverage": ("ce_sp_coverage", "ce_sp_utilization", "ce_ri_coverage", "ce_sp_recommendation"),
    "list_compute": ("ec2_instances", "ec2_volumes", "ec2_addresses"),
    "get_iam_hygiene": ("iam_credential_report",),
    "get_security_findings": ("guardduty_detectors", "guardduty_findings"),
    "get_health_events": ("health_events",),
}


def _datasets_of(tool: str) -> tuple[str, ...]:
    return _TOOL_DATASETS.get(tool, ())
