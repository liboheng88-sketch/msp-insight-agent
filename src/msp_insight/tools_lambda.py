"""Lambda behind AgentCore Gateway (target name: CollectorTarget).

Gateway passes the tool arguments as the event and the tool name in
``context.client_context.custom["bedrockAgentCoreToolName"]`` as ``<Target>___<tool>``.
Each read tool returns {"data": {...}, "unavailable": {...}, "refs": {...}} for one tenant/period.

``delete_unattached_volume`` exists only so the demo can show AgentCore Policy denying a write
action at the gateway. Even if a call ever reached this function, it does nothing.
"""

from __future__ import annotations

import json
import re

from .collectors import READ_TOOLS, RawBundle, assume_customer_session
from .tenants import load_tenant

TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
WRITE_TOOLS = {"delete_unattached_volume"}


def _tool_name(context) -> str:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    full = custom.get("bedrockAgentCoreToolName", "")
    return full.split("___", 1)[-1]


def handler(event, context):
    tool = _tool_name(context)
    if tool in WRITE_TOOLS:
        return {"error": "write actions are disabled in MSP Insight Agent; recommendations require human action"}
    if tool not in READ_TOOLS:
        return {"error": f"unknown tool {tool!r}"}
    tenant_id, period = event.get("tenant_id", ""), event.get("period", "")
    if not TENANT_RE.match(tenant_id) or not PERIOD_RE.match(period):
        return {"error": "tenant_id or period invalid"}
    cfg, external_id = load_tenant(tenant_id)
    session = assume_customer_session(cfg["role_arn"], external_id, f"msp-insight-gw-{tenant_id}",
                                      cfg.get("region", "us-east-1"))
    bundle = RawBundle(tenant_id, period)
    READ_TOOLS[tool](bundle, session, None, cfg.get("linked_account"))
    refs = {k: f"gateway:CollectorTarget___{tool}|{v}" for k, v in bundle.refs.items()}
    # boto3 returns datetimes; Gateway needs JSON
    return json.loads(json.dumps({"data": bundle.data, "unavailable": bundle.unavailable, "refs": refs},
                                 default=str))
