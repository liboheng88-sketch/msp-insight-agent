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
