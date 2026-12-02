"""Web console API (Lambda behind API Gateway HTTP API with a Cognito JWT authorizer).

CloudFront serves the static console and forwards /api/* here, so the browser only talks to one origin.
The ID token travels in the X-Auth-Token header (CloudFront does not forward Authorization
without caching it).

Routes
  GET  /api/config                          public: Cognito ids for the login form
  GET  /api/tenants?period=YYYY-MM          tenants with the status of that period
  POST /api/jobs            {tenant_id, period}   start a report (async)
  GET  /api/jobs/{tenant}/{period}          job record, token draft, evidence, approval
  POST /api/jobs/{tenant}/{period}/approve  {comment}   tam only

Roles (Cognito groups): tam = full access; judge = demo-* tenants only, may not approve.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config

from .tenants import list_tenants

REGION = os.environ.get("AWS_REGION", "us-east-1")
BUCKET = os.environ.get("MSP_BUCKET", "")
RUNTIME_ARN = os.environ.get("MSP_RUNTIME_ARN", "")
TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
s3 = boto3.client("s3", region_name=REGION)


# ---------------------------------------------------------------- helpers

def _resp(status: int, body) -> dict:
    return {"statusCode": status, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(body, ensure_ascii=False, default=str)}


def _claims(event) -> dict:
    return (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims") or {}


def _role(claims: dict) -> str | None:
    groups = claims.get("cognito:groups", "")
    if isinstance(groups, str):
        groups = groups.strip("[]").replace(",", " ").split()
    return "tam" if "tam" in groups else "judge" if "judge" in groups else None


def _allowed(role: str, tenant_id: str) -> bool:
    return role == "tam" or (role == "judge" and tenant_id.startswith("demo-"))


def _get(key: str, as_json: bool = True):
    try:
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode()
    except s3.exceptions.NoSuchKey:
        return None
    return json.loads(body) if as_json else body


def _put(key: str, obj) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(obj, ensure_ascii=False, default=str).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _status(tenant_id: str, period: str) -> dict:
    base = f"{tenant_id}/{period}"
    st = _get(f"jobs/{base}/status.json") or {}
    job = _get(f"jobs/{base}/job.json")
    appr = _get(f"jobs/{base}/approval.json")
    state = st.get("state") or (job.get("status") if job else "none")
    if state not in ("running", "failed") and job:
        state = "approved" if appr else job.get("status", state)
    summary = {"tenant_id": tenant_id, "period": period, "state": state, "started_at": st.get("started_at"),
               "finished_at": st.get("finished_at"), "elapsed_s": st.get("elapsed_s"), "error": st.get("error")}
    if job:
        summary.update(rounds=job.get("rounds"), recommendations=len(job.get("recommendations") or []),
                       collection_mode=job.get("collection_mode"))
    return summary


# ---------------------------------------------------------------- worker (async self-invocation)

def _work(event) -> dict:
    tenant_id, period, user = event["tenant_id"], event["period"], event.get("user", "")
    base = f"{tenant_id}/{period}"
    t0 = time.monotonic()
    _put(f"jobs/{base}/status.json", {"state": "running", "started_at": _now(), "started_by": user})
    try:
        client = boto3.client("bedrock-agentcore", region_name=REGION,
                              config=Config(read_timeout=880, connect_timeout=10, retries={"max_attempts": 2}))
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=RUNTIME_ARN, runtimeSessionId=f"msp-insight-web-{tenant_id}-{period}-{int(time.time())}",
            contentType="application/json", accept="application/json",
            payload=json.dumps({"tenant_id": tenant_id, "period": period}).encode())
        result = json.loads(resp["response"].read().decode())
        state = result.get("status", "done")
        _put(f"jobs/{base}/status.json", {"state": state, "started_at": _now(), "finished_at": _now(),
                                          "elapsed_s": round(time.monotonic() - t0, 1), "started_by": user})
    except Exception as e:  # noqa: BLE001 - surface the failure in the console
        _put(f"jobs/{base}/status.json", {"state": "failed", "error": f"{type(e).__name__}: {e}"[:500],
                                          "finished_at": _now(), "elapsed_s": round(time.monotonic() - t0, 1)})
    return {"ok": True}


# ---------------------------------------------------------------- handler

def previous_month(now: datetime | None = None) -> str:
    """Report month for a run on the 1st: the previous calendar month in UTC+8 (China Standard Time)."""
    now = now or datetime.now(timezone(timedelta(hours=8)))
    first = now.replace(day=1)
    prev_last = first - timedelta(days=1)
    return f"{prev_last.year}-{prev_last.month:02d}"


def _schedule(context) -> dict:
    """EventBridge Scheduler entry point: start one report per tenant for the previous month."""
    period = previous_month()
    started = []
    for t in list_tenants():
        st = _get(f"jobs/{t['tenant_id']}/{period}/status.json") or {}
        if st.get("state") == "running":
            continue
        boto3.client("lambda", region_name=REGION).invoke(
            FunctionName=context.invoked_function_arn, InvocationType="Event",
            Payload=json.dumps({"__worker__": True, "tenant_id": t["tenant_id"], "period": period,
                                "user": "scheduler"}).encode())
        started.append(t["tenant_id"])
    return {"period": period, "started": started}


def handler(event, context):
    if event.get("__worker__"):
        return _work(event)
    if event.get("__schedule__"):
        return _schedule(context)

    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "")
    if path == "/api/config":
        return _resp(200, {"region": REGION, "userPoolId": os.environ.get("MSP_USER_POOL_ID"),
                           "clientId": os.environ.get("MSP_USER_POOL_CLIENT_ID")})

    claims = _claims(event)
    role = _role(claims)
    user = claims.get("email") or claims.get("cognito:username") or "unknown"
    if role is None:
        return _resp(403, {"error": "no role assigned"})

    if method == "GET" and path == "/api/tenants":
        period = (event.get("queryStringParameters") or {}).get("period", "")
        if not PERIOD_RE.match(period):
            return _resp(400, {"error": "period must be YYYY-MM"})
        tenants = [t for t in list_tenants() if _allowed(role, t["tenant_id"])]
        return _resp(200, {"role": role, "user": user,
                           "tenants": [{**t, **_status(t["tenant_id"], period)} for t in tenants]})

    if method == "POST" and path == "/api/jobs":
        body = json.loads(event.get("body") or "{}")
        tenant_id, period = body.get("tenant_id", ""), body.get("period", "")
        if not TENANT_RE.match(tenant_id) or not PERIOD_RE.match(period):
            return _resp(400, {"error": "tenant_id or period invalid"})
        if not _allowed(role, tenant_id):
            return _resp(403, {"error": "tenant not allowed for this role"})
        if (_get(f"jobs/{tenant_id}/{period}/status.json") or {}).get("state") == "running":
            return _resp(409, {"error": "a report for this tenant and period is already running"})
        # a new run supersedes the previous approval (the versioned bucket keeps its history)
        s3.delete_object(Bucket=BUCKET, Key=f"jobs/{tenant_id}/{period}/approval.json")
        boto3.client("lambda", region_name=REGION).invoke(
            FunctionName=context.invoked_function_arn, InvocationType="Event",
            Payload=json.dumps({"__worker__": True, "tenant_id": tenant_id, "period": period, "user": user}).encode())
        _put(f"jobs/{tenant_id}/{period}/status.json", {"state": "running", "started_at": _now(), "started_by": user})
        return _resp(202, {"state": "running"})

    m = re.fullmatch(r"/api/jobs/([a-z0-9-]+)/(\d{4}-\d{2})(/approve)?", path)
    if m:
        tenant_id, period, approve = m.group(1), m.group(2), bool(m.group(3))
        if not TENANT_RE.match(tenant_id) or not PERIOD_RE.match(period) or not _allowed(role, tenant_id):
            return _resp(403, {"error": "tenant not allowed for this role"})
        base = f"{tenant_id}/{period}"
        if approve and method == "POST":
            if role != "tam":
                return _resp(403, {"error": "only the account team (tam) can approve"})
            job = _get(f"jobs/{base}/job.json")
            if not job or job.get("status") != "awaiting_approval":
                return _resp(409, {"error": "report is not awaiting approval"})
            comment = (json.loads(event.get("body") or "{}").get("comment") or "")[:2000]
            appr = {"approved_by": user, "approved_at": _now(), "comment": comment}
            _put(f"jobs/{base}/approval.json", appr)
            return _resp(200, appr)
        if method == "GET" and not approve:
            job = _get(f"jobs/{base}/job.json")
            return _resp(200, {
                "summary": _status(tenant_id, period), "role": role,
                "job": job, "draft": _get(f"reports/{base}/draft.md", as_json=False),
                "evidence": _get(f"evidence/{base}/evidence.json"),
                "approval": _get(f"jobs/{base}/approval.json"),
            })
    return _resp(404, {"error": "not found"})
