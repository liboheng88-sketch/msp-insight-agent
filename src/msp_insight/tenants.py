"""Tenant configuration in SSM Parameter Store (shared by the Runtime and the Gateway Lambda).

  /msp-insight/tenants/<tenant_id>              String, JSON:
      {"label": "...", "role_arn": "...", "region": "us-east-1", "linked_account": null}
  /msp-insight/tenants/<tenant_id>/external-id  SecureString
"""

from __future__ import annotations

import json
import os

import boto3


def load_tenant(tenant_id: str) -> tuple[dict, str]:
    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    cfg = json.loads(ssm.get_parameter(Name=f"/msp-insight/tenants/{tenant_id}")["Parameter"]["Value"])
    ext = ssm.get_parameter(Name=f"/msp-insight/tenants/{tenant_id}/external-id",
                            WithDecryption=True)["Parameter"]["Value"]
    return cfg, ext


def list_tenants() -> list[dict]:
    """Tenant ids and labels only (never role ARNs or secrets)."""
    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    out = []
    for page in ssm.get_paginator("get_parameters_by_path").paginate(Path="/msp-insight/tenants/", Recursive=False):
        for p in page["Parameters"]:
            tid = p["Name"].rsplit("/", 1)[-1]
            try:
                label = json.loads(p["Value"]).get("label", tid)
            except (ValueError, AttributeError):
                label = tid
            out.append({"tenant_id": tid, "label": label})
    return sorted(out, key=lambda t: t["tenant_id"])
