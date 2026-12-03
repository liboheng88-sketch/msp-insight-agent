# Deployment guide

This guide deploys MSP Insight Agent into one AWS account owned by an MSP and onboards a first customer.

> **Read this first.** Steps 1, 2, 5, 11, 12 and 13 use the CloudFormation templates and shell scripts
> in this repository, which were used to build the deployed system. The AgentCore resources
> (Memory, Guardrail, Gateway, Lambda target, Policy engine, permit policy and Runtime) were
> created by hand in the deployed account. **The AWS CLI commands for those resources (steps 3, 4,
> 6 to 10 and 14) were reconstructed from the deployed configuration, read with the
> `get-*` and `list-*` calls, and have not been re-run end to end on a fresh account.** Check
> each command against `aws bedrock-agentcore-control <command> help` for your CLI version, and
> read the status of each resource before you continue.

## Order of work

| Step | What | Depends on |
|---|---|---|
| 0 | Prerequisites and variables | |
| 1 | Platform stack and demo tenant | 0 |
| 2 | Build and upload packages | 1 |
| 3 | AgentCore Memory | 0 |
| 4 | Bedrock Guardrail | 0 |
| 5 | Gateway stack (tools Lambda, Gateway role) | 2 |
| 6 | AgentCore Gateway | 5 |
| 7 | Lambda target `CollectorTarget` | 6 |
| 8 | Policy engine | 0 |
| 9 | Permit policy | 7, 8 |
| 10 | Attach the policy engine to the Gateway (ENFORCE) | 9 |
| 11 | AgentCore Runtime | 1, 2, 3, 4, 10 |
| 12 | Web stack | 2, 11 |
| 13 | Console users | 12 |
| 14 | Customer onboarding | 1 |
| 15 | Verification | all |

Steps 3, 4 and 8 do not depend on the others and can be done at any time before they are needed.
Run every command from the repository root.

## Step 0: Prerequisites and variables

You need:

- An AWS account owned by the MSP, and a principal that can create IAM roles, S3 buckets, Lambda,
  CloudFront, Cognito, API Gateway, EventBridge Scheduler, SSM parameters, CloudFormation stacks,
  Bedrock guardrails and AgentCore resources. The stacks create named IAM roles
  (`--capabilities CAPABILITY_NAMED_IAM`).
- A region that offers Amazon Bedrock AgentCore. The deployed system uses us-east-1. The data bucket
  name in `infra/platform.yaml` ends in `-use1`; the suffix is only a name.
- Amazon Bedrock model access for the model you use. The deployed system uses Claude Sonnet 4.6
  through the inference profile `us.anthropic.claude-sonnet-4-6`. Model access differs per account.
  If you use another model, change the model parameters in step 1 and the model environment
  variables in step 11. There is no default model id in code.
- `uv`, Python 3.12, AWS CLI v2, `zip` and `python3` on the machine that runs the scripts.
- AWS Cost Explorer enabled in each account that is queried.
- Tags. The scripts and templates tag resources with `name=hackthon`, an `owner` tag
  (both required by an account policy of the submitter's account) and `project=msp-insight-agent`. Replace them with your
  own tags before you deploy. Find them with `grep -rn "hackthon" scripts infra`.

Set the variables used below:

```bash
export REGION=us-east-1
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export BUCKET=msp-insight-${ACCOUNT_ID}-use1

# poll a resource until it reports the expected status, e.g.
#   wait_status ACTIVE aws bedrock-agentcore-control get-memory --memory-id "$MEMORY_ID" --query memory.status --output text
wait_status() {
  local want=$1 s=""; shift
  for _ in $(seq 1 60); do s=$("$@" 2>/dev/null) || true; [ "$s" = "$want" ] && return 0; sleep 5; done
  echo "timeout; last status: $s" >&2; return 1
}
```

If a call fails with a transient `SSL validation failed` or `EOF occurred` error, run it again.
The scripts in `scripts/` already retry these errors.

## Step 1: Platform stack and demo tenant

```bash
scripts/deploy_stacks.sh
```

The script:

1. Deploys `infra/platform.yaml` as stack `msp-insight-platform`. It creates the data bucket
   `msp-insight-<account-id>-use1` (versioned, SSE, TLS-only policy, CloudFront may read `web/`) and the
   Runtime execution role `msp-insight-runtime-role`.
2. Creates an ExternalId for the demo tenant (`demo-a` by default, change it with `TENANT=...`) as
   SSM SecureString `/msp-insight/tenants/<tenant>/external-id`.
3. Deploys `customer-onboarding/readonly-role.yaml` as stack `msp-insight-customer-<tenant>` in the
   same account. This is how the deployed demo tenant works: the MSP's own account acts as a customer.
4. Writes the tenant registry entry `/msp-insight/tenants/<tenant>` (label, role ARN, region).

Parameters of `infra/platform.yaml`: `ReadOnlyRoleName` (default `MspInsightAgentReadOnly`),
`AdvisorModelProfile` and `WriterModelProfile` (default `us.anthropic.claude-sonnet-4-6`),
`TestModelProfile` (default `us.anthropic.claude-haiku-4-5-20251001-v1:0`). The script does not pass
overrides. To change a parameter, run `aws cloudformation deploy` for the platform stack yourself with
`--parameter-overrides`, then run the script. Outputs: `BucketName`, `RuntimeRoleArn`.

Read the Runtime role ARN:

```bash
export RUNTIME_ROLE_ARN=$(aws cloudformation describe-stacks --stack-name msp-insight-platform \
  --query "Stacks[0].Outputs[?OutputKey=='RuntimeRoleArn'].OutputValue" --output text)
```

## Step 2: Build and upload the packages

```bash
BUCKET=$BUCKET scripts/build_runtime_zip.sh
```

The script builds, in `build/` (ignored by git), and uploads to the data bucket:

1. the Runtime package for linux/arm64 and Python 3.12 (`artifacts/runtime-<stamp>.zip`), with
   `main.py` as entry file and the dependencies installed with `uv`, including
   `aws-opentelemetry-distro`;
2. the tools Lambda package (`artifacts/tools-<stamp>.zip`);
3. the console files from `web/` to `s3://<bucket>/web/`.

It prints `RUNTIME=artifacts/runtime-<stamp>.zip` and `TOOLS=artifacts/tools-<stamp>.zip`. Keep both:

```bash
export RUNTIME_KEY=artifacts/runtime-<stamp>.zip
export TOOLS_KEY=artifacts/tools-<stamp>.zip
```

## Step 3: AgentCore Memory

The deployed Memory has no memory strategies. The code writes and reads events
(actor = tenant, session `recommendations`). Events expire after 365 days. Keep the name prefix
`msp_insight`: the Runtime role in `infra/platform.yaml` allows `memory/msp_insight*`.

```bash
export MEMORY_ID=$(aws bedrock-agentcore-control create-memory \
  --name msp_insight_memory \
  --description "MSP Insight Agent: per-tenant recommendation history" \
  --event-expiry-duration 365 \
  --query memory.id --output text)
wait_status ACTIVE aws bedrock-agentcore-control get-memory --memory-id "$MEMORY_ID" --query memory.status --output text
echo "$MEMORY_ID"
```

## Step 4: Bedrock Guardrail

The deployed Guardrail blocks AWS access keys, AWS secret keys and passwords in model input and
output (rule R7). It uses version `1`.

```bash
export GUARDRAIL_ID=$(aws bedrock create-guardrail \
  --name msp-insight-report-guardrail \
  --sensitive-information-policy-config '{"piiEntitiesConfig":[
      {"type":"AWS_ACCESS_KEY","action":"BLOCK"},
      {"type":"AWS_SECRET_KEY","action":"BLOCK"},
      {"type":"PASSWORD","action":"BLOCK"}]}' \
  --blocked-input-messaging "Request blocked: it contains credential material." \
  --blocked-outputs-messaging "Report blocked: the draft contained credential material." \
  --query guardrailId --output text)

aws bedrock create-guardrail-version --guardrail-identifier "$GUARDRAIL_ID" --description "v1"
```

The Runtime role allows `bedrock:ApplyGuardrail` on guardrails in the account. The version number printed
by `create-guardrail-version` must be `1`, or set `MSP_GUARDRAIL_VERSION` to it in step 11.

## Step 5: Gateway stack

```bash
aws cloudformation deploy --stack-name msp-insight-gateway \
  --template-file infra/gateway.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides CodeBucket="$BUCKET" ToolsCodeKey="$TOOLS_KEY" \
  --tags project=msp-insight-agent

export TOOLS_LAMBDA_ARN=$(aws cloudformation describe-stacks --stack-name msp-insight-gateway \
  --query "Stacks[0].Outputs[?OutputKey=='ToolsFunctionArn'].OutputValue" --output text)
export GATEWAY_ROLE_ARN=$(aws cloudformation describe-stacks --stack-name msp-insight-gateway \
  --query "Stacks[0].Outputs[?OutputKey=='GatewayServiceRoleArn'].OutputValue" --output text)
```

The stack creates the Lambda `msp-insight-tools` (Python 3.12, arm64, 120 s, 512 MB), its role
(may assume only `MspInsightAgentReadOnly` roles and read tenant parameters) and the Gateway service role
`msp-insight-gateway-role` (may invoke the Lambda and evaluate policies).

## Step 6: AgentCore Gateway

The Gateway is an MCP endpoint with AWS IAM (SigV4) inbound auth. Keep the name prefix `msp-insight-`:
the Runtime role in `infra/platform.yaml` allows `gateway/msp-insight-*`.

```bash
export GATEWAY_ID=$(aws bedrock-agentcore-control create-gateway \
  --name msp-insight-gateway \
  --role-arn "$GATEWAY_ROLE_ARN" \
  --protocol-type MCP \
  --authorizer-type AWS_IAM \
  --exception-level DEBUG \
  --query gatewayId --output text)    # the id has a random suffix
export GATEWAY_ARN=$(aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query gatewayArn --output text)
export GATEWAY_URL=$(aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query gatewayUrl --output text)
wait_status READY aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query status --output text
```

`--exception-level DEBUG` is what the deployed Gateway uses. Omit it if you do not want detailed error
messages returned to callers.

## Step 7: Lambda target `CollectorTarget`

The target exposes the seven tools of `infra/tool_schema.json`. The name `CollectorTarget` is used by the
code (`src/msp_insight/gateway_client.py`) and by the Cedar policy, which names actions as
`CollectorTarget___<tool>`. Authentication to the Lambda is the Gateway's IAM role.

```bash
python3 - > target-config.json <<'PY'
import json, os
print(json.dumps({"mcp": {"lambda": {
    "lambdaArn": os.environ["TOOLS_LAMBDA_ARN"],
    "toolSchema": {"inlinePayload": json.load(open("infra/tool_schema.json"))}}}}))
PY

aws bedrock-agentcore-control create-gateway-target \
  --gateway-identifier "$GATEWAY_ID" \
  --name CollectorTarget \
  --description "Read-only AWS data collection (plus one write tool for the Policy demo)" \
  --target-configuration file://target-config.json \
  --credential-provider-configurations '[{"credentialProviderType":"GATEWAY_IAM_ROLE"}]' \
  --metadata-configuration '{"allowedRequestHeaders":["x-amzn-bedrock-agentcore-policy-session-id"]}'

aws bedrock-agentcore-control list-gateway-targets --gateway-identifier "$GATEWAY_ID"   # status READY
rm target-config.json
```

The deployed target has the `allowedRequestHeaders` setting shown above. It is part of the live
configuration; the code does not set that header.

The write tool `delete_unattached_volume` is listed only to show that Policy blocks it. The tools Lambda
refuses it as well.

## Step 8: Policy engine

```bash
export POLICY_ENGINE_ID=$(aws bedrock-agentcore-control create-policy-engine \
  --name msp_insight_policy_engine \
  --description "MSP Insight Agent: read-only, default deny" \
  --query policyEngineId --output text)
wait_status ACTIVE aws bedrock-agentcore-control get-policy-engine --policy-engine-id "$POLICY_ENGINE_ID" --query status --output text
export POLICY_ENGINE_ARN=$(aws bedrock-agentcore-control get-policy-engine --policy-engine-id "$POLICY_ENGINE_ID" --query policyEngineArn --output text)
```

Keep the name prefix `msp_insight`: the Gateway role in `infra/gateway.yaml` allows `policy-engine/msp_insight*`.

## Step 9: Permit policy

A policy that names actions must name one specific Gateway ARN. This is why the Gateway (step 6) and
the target (step 7, which defines the action names) come first. In ENFORCE mode everything not permitted is denied.

```bash
grep -v '^//' policies/permit_readonly_tools.cedar.tmpl | sed "s|<gateway-arn>|$GATEWAY_ARN|" > permit.cedar

python3 -c 'import json; print(json.dumps({"cedar": {"statement": open("permit.cedar").read()}}))' > policy-definition.json

export POLICY_ID=$(aws bedrock-agentcore-control create-policy \
  --policy-engine-id "$POLICY_ENGINE_ID" \
  --name permit_readonly_tools \
  --description "Allow only the read-only collection tools" \
  --definition file://policy-definition.json \
  --query policyId --output text)
wait_status ACTIVE aws bedrock-agentcore-control get-policy --policy-engine-id "$POLICY_ENGINE_ID" --policy-id "$POLICY_ID" --query status --output text
rm permit.cedar policy-definition.json
```

If the status becomes `CREATE_FAILED`, read `statusReasons` with `get-policy`. During the original
deployment the first attempt failed because the statement named an action (`CollectorTarget___load_offline_bundle`)
that is not a tool of the target. Every action in the statement must match a tool in the target.
Create the corrected policy under a new name.

The two other templates in `policies/` (`tenant_binding.cedar.tmpl`, `judge_demo_only.cedar.tmpl`) are drafts
and are not enabled; see `policies/README.md`.

## Step 10: Attach the policy engine to the Gateway

The deployed Gateway was updated with the engine after the policy existed. `update-gateway` replaces the
whole Gateway configuration, so repeat the settings from step 6:

```bash
aws bedrock-agentcore-control update-gateway \
  --gateway-identifier "$GATEWAY_ID" \
  --name msp-insight-gateway \
  --role-arn "$GATEWAY_ROLE_ARN" \
  --protocol-type MCP \
  --authorizer-type AWS_IAM \
  --exception-level DEBUG \
  --policy-engine-configuration "arn=$POLICY_ENGINE_ARN,mode=ENFORCE"
wait_status READY aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query status --output text
aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" --query policyEngineConfiguration
```

The last command must show `"mode": "ENFORCE"`.

## Step 11: AgentCore Runtime

The Runtime is a direct code deployment from the S3 zip. The entry point must be
`["opentelemetry-instrument", "main.py"]`. Without ADOT the Runtime emits no traces.

```bash
aws bedrock-agentcore-control create-agent-runtime \
  --agent-runtime-name msp_insight_agent \
  --agent-runtime-artifact "{\"codeConfiguration\":{\"code\":{\"s3\":{\"bucket\":\"$BUCKET\",\"prefix\":\"$RUNTIME_KEY\"}},\"runtime\":\"PYTHON_3_12\",\"entryPoint\":[\"opentelemetry-instrument\",\"main.py\"]}}" \
  --role-arn "$RUNTIME_ROLE_ARN" \
  --network-configuration '{"networkMode":"PUBLIC"}' \
  --lifecycle-configuration '{"idleRuntimeSessionTimeout":900,"maxLifetime":28800}' \
  --environment-variables "{
      \"MSP_ADVISOR_MODEL_ID\":\"us.anthropic.claude-sonnet-4-6\",
      \"MSP_WRITER_MODEL_ID\":\"us.anthropic.claude-sonnet-4-6\",
      \"MSP_BUCKET\":\"$BUCKET\",
      \"MSP_GATEWAY_URL\":\"$GATEWAY_URL\",
      \"MSP_GUARDRAIL_ID\":\"$GUARDRAIL_ID\",
      \"MSP_GUARDRAIL_VERSION\":\"1\",
      \"MSP_MEMORY_ID\":\"$MEMORY_ID\"}" \
  --output json > runtime.json

export RUNTIME_ID=$(python3 -c 'import json; print(json.load(open("runtime.json"))["agentRuntimeId"])')
export RUNTIME_ARN=$(python3 -c 'import json; print(json.load(open("runtime.json"))["agentRuntimeArn"])')
rm runtime.json
wait_status READY aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RUNTIME_ID" --query status --output text
```

What the variables do is listed in the README (section "Configuration"). `MSP_GATEWAY_URL` makes the Runtime read
customer data only through the Gateway, so that Policy authorizes every call. Without it the Runtime assumes
the customer role directly.

To deploy new code later, build a new zip (step 2) and run `update-agent-runtime`. It needs the artifact, role and
network settings again, and it replaces the environment variables, so pass all of them again:

```bash
aws bedrock-agentcore-control update-agent-runtime --agent-runtime-id "$RUNTIME_ID" \
  --agent-runtime-artifact "<same JSON as above with the new prefix>" \
  --role-arn "$RUNTIME_ROLE_ARN" --network-configuration '{"networkMode":"PUBLIC"}' \
  --lifecycle-configuration '{"idleRuntimeSessionTimeout":900,"maxLifetime":28800}' \
  --metadata-configuration '{"requireMMDSV2":true}' \
  --environment-variables "<same JSON as above>"
```

Traces: the Runtime role already allows the X-Ray and CloudWatch calls ADOT needs. The deployed account
shows the traces in CloudWatch under GenAI Observability and Transaction Search.
[TBD: confirm whether CloudWatch Transaction Search was enabled by hand in the deployed account, and the
exact steps.]

## Step 12: Web stack

`infra/web.yaml` creates the Cognito user pool and groups (`tam`, `judge`), the HTTP API with a JWT
authorizer, the API Lambda `msp-insight-api`, CloudFront with an S3 origin (OAC, `web/` only) and an `/api/*`
origin, a response headers policy (CSP `script-src 'self'`), and the monthly schedule
`msp-insight-monthly-reports` (`cron(0 2 1 * ? *)`, time zone Asia/Shanghai). The console files were uploaded
to `s3://<bucket>/web/` in step 2.

```bash
aws cloudformation deploy --stack-name msp-insight-web \
  --template-file infra/web.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides CodeBucket="$BUCKET" ApiCodeKey="$TOOLS_KEY" RuntimeArn="$RUNTIME_ARN" \
  --tags project=msp-insight-agent

aws cloudformation describe-stacks --stack-name msp-insight-web --query "Stacks[0].Outputs" --output table
```

The API Lambda uses the same zip as the tools Lambda. Outputs: `ConsoleUrl`, `DistributionArn`, `UserPoolId`,
`UserPoolClientId`. The first CloudFront deployment takes several minutes.

The schedule starts a report for every registered tenant, for the previous month, on the 1st of each month.
It is enabled when the stack is created. Disable it in the EventBridge Scheduler console if you want to
wait until your tenants are registered.

## Step 13: Console users

```bash
export POOL=$(aws cloudformation describe-stacks --stack-name msp-insight-web \
  --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)
POOL="$POOL" TAM_EMAIL=<your-tam-address> scripts/create_console_users.sh
```

You must set `POOL` and `TAM_EMAIL`: the defaults in the script belong to the submitter's account. The script
creates two users, generates their passwords locally, sets them as permanent and stores them as SSM
SecureString:

| User | Group | Access | Password parameter |
|---|---|---|---|
| `TAM_EMAIL` | `tam` | all tenants, can approve | `/msp-insight/console/tam-password` |
| `JUDGE_EMAIL` (default `judge@msp-insight-demo.example`) | `judge` | tenants whose id starts with `demo-`, cannot approve, personal data always masked | `/msp-insight/console/judge-password` |

Read a password:

```bash
aws ssm get-parameter --name /msp-insight/console/judge-password --with-decryption --query Parameter.Value --output text
```

The script also tags the parameters with the `name` and `owner` tags of the submitter's account. Edit those tags first
(step 0). Run the script yourself in a terminal. Do not paste passwords into chat or tickets.

## Step 14: Customer onboarding

Tenant ids match `^[a-z0-9][a-z0-9-]{1,40}$`. A tenant whose id starts with `demo-` is visible to the `judge` group.
Use another prefix for real customers. The steps below are for a real customer in a separate account.

**1. The MSP creates an ExternalId and stores it.**

```bash
TENANT=acme-prod
EXT=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
aws ssm put-parameter --name "/msp-insight/tenants/$TENANT/external-id" --type SecureString --value "$EXT"
echo "$EXT"     # send to the customer by a different channel than the role ARN request; do not keep it in shell history
unset EXT
```

**2. The customer deploys the read-only role in their account**, with their own credentials:

```bash
aws cloudformation deploy --stack-name msp-insight-readonly \
  --template-file customer-onboarding/readonly-role.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides MspAccountId=<msp-account-id> ExternalId=<external-id> IncludeCostExplorer=true

aws cloudformation describe-stacks --stack-name msp-insight-readonly \
  --query "Stacks[0].Outputs[?OutputKey=='RoleArn'].OutputValue" --output text
```

Template parameters: `MspAccountId` (12 digits, the MSP account), `ExternalId` (at least 16 characters, `NoEcho`),
`IncludeCostExplorer` (`true` or `false`; `false` when billing data is read from another account).
The role is `MspInsightAgentReadOnly`. Its trust policy allows only the MSP account and requires the
ExternalId. Its permissions are read-only: EC2/RDS describe calls, the IAM credential report, GuardDuty, Security Hub,
AWS Config rule compliance, AWS Health, Compute Optimizer and, if enabled, Cost Explorer read calls.
The role name is fixed in the template. It must match the `ReadOnlyRoleName` parameter of the MSP stacks
(default `MspInsightAgentReadOnly`), because the MSP roles may assume only roles with that name.

The customer sends back the role ARN.

**3. The MSP registers the tenant.**

```bash
aws ssm put-parameter --name "/msp-insight/tenants/$TENANT" --type String --overwrite \
  --value '{"label":"<customer display name>","role_arn":"<role-arn>","region":"us-east-1","linked_account":null}'
```

`region` is the region the collectors query. `linked_account` is optional: when you set a 12-digit account id,
the Cost Explorer calls are filtered to that linked account.

**4. Check.** The tenant appears in the console (the console lists the tenants under `/msp-insight/tenants/`).
Run a report as in step 15.

Customers in the AWS China partitions cannot use this cross-account pattern from a global-partition
account. The code has an offline loader for CloudShell output (`collectors.load_offline`), which is not exposed in the console.

## Step 15: Verification

Set up the local environment once:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv -e ".[dev]"
```

**Policy: one Gateway allows a read tool and denies the write tool.**

```bash
.venv/bin/python scripts/policy_demo.py "$GATEWAY_URL" demo-a 2026-11
```

Expected: `ALLOWED  list_compute` with the dataset sizes, then `DENIED   delete_unattached_volume` with the text
`Tool Execution Denied: Tool call not allowed due to policy enforcement [No policy applies to the request (denied by default).]`.
The caller needs `bedrock-agentcore:InvokeGateway` on the Gateway, and the tenant `demo-a` must exist (step 1).
Use a month for which the account has cost data.

**Runtime: generate one report.**

```bash
.venv/bin/python scripts/invoke.py "$RUNTIME_ARN" demo-a 2026-11 out.json
```

The script prints a summary (status, review rounds, timings, review history, unavailable data sources,
the S3 locations) and writes the full response to `out.json`. The caller needs
`bedrock-agentcore:InvokeAgentRuntime`. Measured runs in the deployed account took 75.6 s and 104.2 s with one review round, and up to 220.6 s with three rounds (all including collection).
Expected status: `awaiting_approval` (`review_failed` if the Reviewer still fails after 3 rounds).
Then check the output in the data bucket:

```bash
aws s3 ls "s3://$BUCKET/reports/demo-a/2026-11/"
aws s3 ls "s3://$BUCKET/jobs/demo-a/2026-11/"
```

**Console.**

1. Open the `ConsoleUrl` from step 12 and sign in with a `tam` user.
2. Select the tenant and the month, open the report, click a figure to see its evidence record.
3. Approve it. The approval is bound to that version of the job record. Run the report again and
   the approval is void.
4. Sign in with the `judge` user: only `demo-*` tenants are listed, the approve action is not available,
   and personal data is masked.

**Schedule and traces.**

```bash
aws scheduler get-schedule --name msp-insight-monthly-reports --query '{expr:ScheduleExpression,tz:ScheduleExpressionTimezone,state:State}'
```

Traces: CloudWatch console, GenAI Observability, Bedrock AgentCore, agent `msp_insight_agent`
(service name `msp_insight_agent.DEFAULT`).

**Tests (no AWS calls).**

```bash
.venv/bin/python -m pytest -q
```

If your default credentials come from `aws login`, run `uv pip install --python .venv "botocore[crt]"` first.

## Teardown

[DEPLOYED_RESOURCES.md](DEPLOYED_RESOURCES.md) lists the resources of the deployed account and the order of deletion.
For your own deployment, use your resource ids. In short: delete the schedule, the web stack, the Runtime, the Gateway
target, the Gateway, the policy engine, the Memory, the Guardrail, the gateway stack and
the customer stacks. Empty the data bucket, including all object versions, before you delete the platform stack.
