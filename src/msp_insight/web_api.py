"""Web console API (Lambda behind API Gateway HTTP API with a Cognito JWT authorizer).

CloudFront serves the static console and forwards /api/* here, so the browser only talks to one origin.
The ID token travels in the X-Auth-Token header (CloudFront does not forward Authorization
without caching it).

Routes
  GET  /api/config                          public: Cognito ids for the login form
  GET  /api/tenants?period=YYYY-MM          tenants with the status of that period
  POST /api/jobs            {tenant_id, period}   start a report (async)
  GET  /api/jobs/{tenant}/{period}          job record, token draft, evidence, approval, job_version
  POST /api/jobs/{tenant}/{period}/approve  {comment, job_version}   tam only

Roles (Cognito groups): tam = full access; judge = demo-* tenants only, may not approve.

An approval is bound to one version of job.json (S3 VersionId; the bucket is versioned). Any new run,
whoever starts it (console, scheduler, CLI), writes a new version, so an earlier approval no longer
counts and the report must be approved again. The approve request carries the version the reviewer
opened; if the report changed since, it is refused.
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
EMAIL_RE = re.compile(r"\b([A-Za-z0-9])[A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
ACCOUNT_RE = re.compile(r"(?<![\w-])\d{12}(?![\w-])")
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


def mask_personal_data(obj):
    """Mask e-mail addresses (IAM user names are often e-mails) and 12-digit AWS account ids in every string.

    Judges always get the masked view; the account team can ask for it (?mask=1), for example to record a
    public demo. Only strings change, so figures, evidence ids and the JSON structure stay intact.
    """
    if isinstance(obj, str):
        return ACCOUNT_RE.sub("************", EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", obj))
    if isinstance(obj, list):
        return [mask_personal_data(x) for x in obj]
    if isinstance(obj, dict):
        return {mask_personal_data(k): mask_personal_data(v) for k, v in obj.items()}
    return obj


def _get(key: str, as_json: bool = True):
    try:
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode()
    except s3.exceptions.NoSuchKey:
        return None
    return json.loads(body) if as_json else body


def _put(key: str, obj) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(obj, ensure_ascii=False, default=str).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256")


def _get_versioned(key: str) -> tuple[dict | None, str | None, str | None]:
    """(parsed JSON, version, last-modified ISO time). Version is the S3 VersionId, or the ETag if unversioned."""
    try:
        r = s3.get_object(Bucket=BUCKET, Key=key)
    except s3.exceptions.NoSuchKey:
        return None, None, None
    version = r.get("VersionId") or str(r.get("ETag", "")).strip('"') or None
    modified = r["LastModified"].astimezone(timezone.utc).isoformat(timespec="seconds")
    return json.loads(r["Body"].read().decode()), version, modified


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load(tenant_id: str, period: str) -> dict:
    base = f"{tenant_id}/{period}"
    job, version, modified = _get_versioned(f"jobs/{base}/job.json")
    appr = _get(f"jobs/{base}/approval.json")
    valid = bool(appr and version and appr.get("job_version") == version)
    return {"status": _get(f"jobs/{base}/status.json") or {}, "job": job, "version": version,
            "job_finished_at": (job or {}).get("finished_at") or modified,
            "approval": appr if valid else None, "superseded_approval": appr if appr and not valid else None}


def _summary(tenant_id: str, period: str, rec: dict) -> dict:
    st, job = rec["status"], rec["job"]
    # status.json is written by console and scheduler runs only; a run started elsewhere (CLI) leaves the
    # previous run's status behind, so a job record newer than the status file describes the latest run.
    st_time = st.get("started_at") if st.get("state") == "running" else st.get("finished_at") or st.get("started_at")
    job_is_newer = bool(job and rec["job_finished_at"] and (not st_time or rec["job_finished_at"] > st_time))
    if job_is_newer:
        state = "approved" if rec["approval"] else job.get("status", "none")
        times = {"started_at": job.get("started_at"), "finished_at": rec["job_finished_at"],
                 "elapsed_s": job.get("elapsed_s"), "error": None}
    else:
        state = st.get("state") or "none"
        if state not in ("running", "failed") and job:
            state = "approved" if rec["approval"] else job.get("status", state)
        times = {k: st.get(k) for k in ("started_at", "finished_at", "elapsed_s", "error")}
    summary = {"tenant_id": tenant_id, "period": period, "state": state, **times}
    if job:
        summary.update(rounds=job.get("rounds"), recommendations=len(job.get("recommendations") or []),
                       collection_mode=job.get("collection_mode"))
    return summary


def _status(tenant_id: str, period: str) -> dict:
    return _summary(tenant_id, period, _load(tenant_id, period))


# ---------------------------------------------------------------- worker (async self-invocation)

def _work(event) -> dict:
    tenant_id, period, user = event["tenant_id"], event["period"], event.get("user", "")
    base = f"{tenant_id}/{period}"
    t0, started = time.monotonic(), _now()
    _put(f"jobs/{base}/status.json", {"state": "running", "started_at": started, "started_by": user})
    try:
        client = boto3.client("bedrock-agentcore", region_name=REGION,
                              config=Config(read_timeout=880, connect_timeout=10, retries={"max_attempts": 2}))
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=RUNTIME_ARN, runtimeSessionId=f"msp-insight-web-{tenant_id}-{period}-{int(time.time())}",
            contentType="application/json", accept="application/json",
            payload=json.dumps({"tenant_id": tenant_id, "period": period}).encode())
        result = json.loads(resp["response"].read().decode())
        state = result.get("status", "done")
        _put(f"jobs/{base}/status.json", {"state": state, "started_at": started, "finished_at": _now(),
                                          "elapsed_s": round(time.monotonic() - t0, 1), "started_by": user})
    except Exception as e:  # noqa: BLE001 - surface the failure in the console
        _put(f"jobs/{base}/status.json", {"state": "failed", "error": f"{type(e).__name__}: {e}"[:500],
                                          "started_at": started, "finished_at": _now(),
                                          "elapsed_s": round(time.monotonic() - t0, 1), "started_by": user})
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
        if _status(t["tenant_id"], period)["state"] == "running":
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
    query = event.get("queryStringParameters") or {}
    mask = role == "judge" or query.get("mask") == "1"

    if method == "GET" and path == "/api/tenants":
        period = query.get("period", "")
        if not PERIOD_RE.match(period):
            return _resp(400, {"error": "period must be YYYY-MM"})
        tenants = [t for t in list_tenants() if _allowed(role, t["tenant_id"])]
        return _resp(200, {"role": role, "user": user, "masked": mask, "tenants": [
            mask_personal_data(s) if mask else s for s in ({**t, **_status(t["tenant_id"], period)} for t in tenants)]})

    if method == "POST" and path == "/api/jobs":
        body = json.loads(event.get("body") or "{}")
        tenant_id, period = body.get("tenant_id", ""), body.get("period", "")
        if not TENANT_RE.match(tenant_id) or not PERIOD_RE.match(period):
            return _resp(400, {"error": "tenant_id or period invalid"})
        if not _allowed(role, tenant_id):
            return _resp(403, {"error": "tenant not allowed for this role"})
        if _status(tenant_id, period)["state"] == "running":
            return _resp(409, {"error": "a report for this tenant and period is already running"})
        # no need to clear the approval: the new run writes a new job.json version, which voids it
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
            rec = _load(tenant_id, period)
            job = rec["job"]
            if not job or job.get("status") != "awaiting_approval":
                return _resp(409, {"error": "report is not awaiting approval"})
            body = json.loads(event.get("body") or "{}")
            if body.get("job_version") != rec["version"]:
                return _resp(409, {"error": "the report changed after you opened it; reload and review it again"})
            if rec["approval"]:
                return _resp(409, {"error": "this version of the report is already approved"})
            appr = {"approved_by": user, "approved_at": _now(), "comment": (body.get("comment") or "")[:2000],
                    "job_version": rec["version"], "report_finished_at": rec["job_finished_at"]}
            _put(f"jobs/{base}/approval.json", appr)
            return _resp(200, appr)
        if method == "GET" and not approve:
            rec = _load(tenant_id, period)
            body = {
                "summary": _summary(tenant_id, period, rec),
                "job": rec["job"], "draft": _get(f"reports/{base}/draft.md", as_json=False),
                "evidence": _get(f"evidence/{base}/evidence.json"),
                "approval": rec["approval"], "superseded_approval": rec["superseded_approval"],
            }
            # role, version and the masking flag are control data and are never rewritten
            return _resp(200, {**(mask_personal_data(body) if mask else body),
                               "role": role, "job_version": rec["version"], "masked": mask})
    return _resp(404, {"error": "not found"})
