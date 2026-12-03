"""Offline tests for the Gateway Lambda routing, the Gateway client parsing and web API authorization."""

import json
from types import SimpleNamespace

from msp_insight import gateway_client, tools_lambda, web_api


def ctx(tool):
    return SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": f"CollectorTarget___{tool}"}))


def test_write_tool_is_refused_even_if_policy_were_bypassed():
    out = tools_lambda.handler({"tenant_id": "demo-a", "volume_id": "vol-0aaa1111"}, ctx("delete_unattached_volume"))
    assert "write actions are disabled" in out["error"]


def test_unknown_tool_and_bad_input():
    assert "unknown tool" in tools_lambda.handler({}, ctx("rm_rf"))["error"]
    assert "invalid" in tools_lambda.handler({"tenant_id": "../x", "period": "2026-11"}, ctx("list_compute"))["error"]


def test_gateway_response_parsing_json_and_sse():
    msg = {"jsonrpc": "2.0", "id": "1", "result": {"content": [{"type": "text", "text": json.dumps({"data": {}})}]}}
    assert gateway_client._parse(json.dumps(msg), "application/json") == msg
    sse = "event: message\ndata: " + json.dumps(msg) + "\n\n"
    assert gateway_client._parse(sse, "text/event-stream") == msg


def test_web_roles_and_tenant_scope():
    assert web_api._role({"cognito:groups": "[tam]"}) == "tam"
    assert web_api._role({"cognito:groups": ["judge"]}) == "judge"
    assert web_api._role({}) is None
    assert web_api._allowed("judge", "demo-a") and not web_api._allowed("judge", "acme")
    assert web_api._allowed("tam", "acme")


def test_web_rejects_requests_without_role():
    ev = {"requestContext": {"http": {"method": "GET"}, "authorizer": {"jwt": {"claims": {}}}},
          "rawPath": "/api/tenants", "queryStringParameters": {"period": "2026-11"}}
    assert web_api.handler(ev, None)["statusCode"] == 403


def test_judge_cannot_approve():
    ev = {"requestContext": {"http": {"method": "POST"}, "authorizer": {"jwt": {"claims": {"cognito:groups": "[judge]"}}}},
          "rawPath": "/api/jobs/demo-a/2026-11/approve", "body": "{}"}
    assert web_api.handler(ev, None)["statusCode"] == 403


def test_scheduler_period_is_previous_month_in_utc8():
    from datetime import datetime, timedelta, timezone
    cst = timezone(timedelta(hours=8))
    assert web_api.previous_month(datetime(2027, 1, 1, 2, 0, tzinfo=cst)) == "2026-12"
    assert web_api.previous_month(datetime(2026, 12, 1, 2, 0, tzinfo=cst)) == "2026-11"


# ---------------------------------------------------------------- approval bound to the report version

class FakeS3:
    """Versioned bucket: every put creates a new VersionId and LastModified."""

    class NoSuchKey(Exception):
        pass

    def __init__(self):
        from datetime import datetime, timezone
        self.exceptions = SimpleNamespace(NoSuchKey=self.NoSuchKey)
        self.objects: dict[str, tuple[bytes, str, object]] = {}
        self.clock = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)
        self.n = 0

    def put(self, key, obj, minutes_later=1):
        from datetime import timedelta
        self.n += 1
        self.clock += timedelta(minutes=minutes_later)
        self.objects[key] = (json.dumps(obj).encode(), f"v{self.n}", self.clock)

    def put_object(self, Bucket, Key, Body, **_):
        self.put(Key, json.loads(Body))

    def get_object(self, Bucket, Key):
        import io
        if Key not in self.objects:
            raise self.NoSuchKey(Key)
        body, version, modified = self.objects[Key]
        return {"Body": io.BytesIO(body), "VersionId": version, "LastModified": modified}


def tam_event(method, path, body=None):
    return {"requestContext": {"http": {"method": method},
                               "authorizer": {"jwt": {"claims": {"cognito:groups": "[tam]", "email": "tam@example.com"}}}},
            "rawPath": path, "body": json.dumps(body or {})}


def detail():
    return json.loads(web_api.handler(tam_event("GET", "/api/jobs/demo-a/2026-11"), None)["body"])


def approve(version):
    return web_api.handler(tam_event("POST", "/api/jobs/demo-a/2026-11/approve", {"job_version": version}), None)


def test_approval_is_bound_to_the_report_version(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(web_api, "s3", fake)
    fake.put("jobs/demo-a/2026-11/job.json", {"status": "awaiting_approval", "rounds": 1})
    d = detail()
    assert d["summary"]["state"] == "awaiting_approval" and d["approval"] is None
    assert approve(d["job_version"])["statusCode"] == 200
    assert detail()["summary"]["state"] == "approved"
    assert approve(d["job_version"])["statusCode"] == 409  # already approved

    # a re-run from anywhere (here: the CLI, which writes no status.json) voids the approval
    fake.put("jobs/demo-a/2026-11/job.json", {"status": "awaiting_approval", "rounds": 2})
    d2 = detail()
    assert d2["summary"]["state"] == "awaiting_approval" and d2["approval"] is None
    assert d2["superseded_approval"]["approved_by"] == "tam@example.com"
    assert approve(d["job_version"])["statusCode"] == 409  # reviewer opened the old version
    assert approve(d2["job_version"])["statusCode"] == 200


def test_approval_without_a_version_does_not_count(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(web_api, "s3", fake)
    fake.put("jobs/demo-a/2026-11/job.json", {"status": "awaiting_approval"})
    fake.put("jobs/demo-a/2026-11/approval.json", {"approved_by": "x", "approved_at": "2026-12-02T18:48:24+00:00"})
    assert detail()["summary"]["state"] == "awaiting_approval"
    assert approve(None)["statusCode"] == 409


def test_newer_job_record_wins_over_a_stale_status_file(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(web_api, "s3", fake)
    base = "jobs/demo-a/2026-11"
    fake.put(f"{base}/status.json", {"state": "awaiting_approval", "started_at": "2026-12-02T18:46:51+00:00",
                                     "finished_at": "2026-12-02T18:48:05+00:00", "elapsed_s": 74.1})
    fake.put(f"{base}/job.json", {"status": "awaiting_approval", "elapsed_s": 151.3,
                                  "started_at": "2026-12-03T01:59:49+00:00", "finished_at": "2026-12-03T02:02:20+00:00"})
    s = web_api._status("demo-a", "2026-11")
    assert (s["elapsed_s"], s["finished_at"]) == (151.3, "2026-12-03T02:02:20+00:00")

    # a console run in progress: the job record is older than the run's start, so it stays "running"
    fake.put(f"{base}/status.json", {"state": "running", "started_at": "2026-12-03T03:00:00+00:00"})
    assert web_api._status("demo-a", "2026-11")["state"] == "running"
    # the Runtime finished but the worker never wrote the final status: the newer job record resolves it
    fake.put(f"{base}/job.json", {"status": "review_failed", "finished_at": "2026-12-03T03:02:30+00:00"})
    assert web_api._status("demo-a", "2026-11")["state"] == "review_failed"


# ---------------------------------------------------------------- personal data masking

def test_masking_changes_strings_only():
    data = {"draft": "MFA missing for alice.wang@example.com and zoe.li@example.com",
            "arn": "arn:aws:iam::123456789012:user/x", "cost": 559.12, "count": 6,
            "ids": ["ev-2026-11-ce-0004", "ses-smtp-user.20260521-153850", "vol-068d63c147533a530"],
            "sha": "a" * 20 + "123456789012" + "b" * 32,
            "users": {"nick.niu@partner.example.cn": 1}}
    m = web_api.mask_personal_data(data)
    assert m["draft"] == "MFA missing for a***@example.com and z***@example.com"
    assert m["arn"] == "arn:aws:iam::************:user/x"
    assert (m["cost"], m["count"], m["ids"], m["sha"]) == (559.12, 6, data["ids"], data["sha"])
    assert m["users"] == {"n***@partner.example.cn": 1}


def test_judge_always_gets_masked_data_and_tam_can_opt_in(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(web_api, "s3", fake)
    fake.put("jobs/demo-a/2026-11/job.json", {"status": "awaiting_approval",
                                              "recommendations": [{"resource_ids": ["alice.wang@example.com"]}]})

    def get(groups, query=None):
        ev = {"requestContext": {"http": {"method": "GET"},
                                 "authorizer": {"jwt": {"claims": {"cognito:groups": groups, "email": "x@example.com"}}}},
              "rawPath": "/api/jobs/demo-a/2026-11", "queryStringParameters": query}
        return json.loads(web_api.handler(ev, None)["body"])

    judge = get("[judge]", {"mask": "0"})  # a judge cannot switch masking off
    assert judge["masked"] and judge["job"]["recommendations"][0]["resource_ids"] == ["a***@example.com"]
    assert judge["job_version"] == "v1"
    assert get("[tam]")["job"]["recommendations"][0]["resource_ids"] == ["alice.wang@example.com"]
    assert get("[tam]", {"mask": "1"})["job"]["recommendations"][0]["resource_ids"] == ["a***@example.com"]
