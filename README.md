# MSP Insight Agent: Evidence-Backed AI Customer Reports

AWS MSP AI Hackathon, Track 1: Run Your MSP Better.

MSP Insight Agent is a multi-agent system that produces the monthly service report for each
customer of an AWS Managed Service Provider. It runs on Amazon Bedrock AgentCore and uses two
Strands Agents (an Advisor and a Writer). It collects each customer's AWS cost, resource, security
and Reserved Instance / Savings Plans data with read-only access, and computes every figure in
deterministic Python code. The agents cite figures only as evidence tokens. A deterministic
Reviewer checks every draft. The account team (TAM) reviews and approves the report in a web
console, and the system tracks last month's recommendations against live inventory.

The team that built it is an MSP with more than 40 managed customer accounts. A standard report
took about 3 hours of engineer time, and complex customers took up to 3 working days (team-reported
values, not measured by the system).

## Architecture

![Architecture](docs/architecture.png)

One report run is drawn in [docs/pipeline.png](docs/pipeline.png) (SVG sources next to the PNGs). The
high-level design document is [docs/HLD_MSP_Insight_Agent.pdf](docs/HLD_MSP_Insight_Agent.pdf).

Deployed in one AWS account owned by the MSP, region us-east-1:

| Component | Role |
|---|---|
| AgentCore Runtime `msp_insight_agent` | Hosts the pipeline (`src/msp_insight/app.py`). Direct code deployment from an S3 zip (Python 3.12, arm64), started under ADOT (`opentelemetry-instrument`). |
| Strands Agents | Advisor and Writer, with structured output (Pydantic models). |
| Amazon Bedrock | Claude Sonnet 4.6 through the inference profile `us.anthropic.claude-sonnet-4-6`, temperature 0.2. |
| Amazon Bedrock Guardrails | Blocks AWS access keys, secret keys and passwords in model input and output (rule R7). |
| AgentCore Gateway | MCP endpoint with AWS IAM (SigV4) inbound auth and one Lambda target, `CollectorTarget`. |
| Lambda `msp-insight-tools` | Seven tools behind the Gateway: six read-only collectors and one write tool that exists only to show that Policy blocks it. Each call assumes the customer's read-only role. |
| AgentCore Policy | Cedar policy engine attached to the Gateway in ENFORCE mode: default deny, one `permit` for the six read-only tools. |
| AgentCore Memory | Stores each tenant's recommendations per period. |
| AgentCore Observability | Runtime traces (OpenTelemetry via ADOT) in Amazon CloudWatch. |
| Web console | CloudFront (static console and `/api/*`), S3 origin with OAC, API Gateway HTTP API with a Cognito JWT authorizer, Lambda `msp-insight-api`. |
| Amazon Cognito | Groups `tam` (all tenants, can approve) and `judge` (demo tenants only, cannot approve). |
| Amazon EventBridge Scheduler | `msp-insight-monthly-reports`: the 1st of each month, 02:00 Asia/Shanghai. |
| Customer side | One CloudFormation template, `customer-onboarding/readonly-role.yaml`, creating the read-only role `MspInsightAgentReadOnly`. |
| Tenant registry | SSM Parameter Store `/msp-insight/tenants/<tenant>`. The ExternalId is a SecureString. |
| Data bucket (S3) | Versioned, SSE, TLS-only. Prefixes: `reports/`, `evidence/`, `jobs/`, `artifacts/`, `web/`. |

Not used: Amazon DynamoDB, AWS CDK, AgentCore Code Interpreter, AgentCore Evaluations, AgentCore
Identity OAuth flows, Strands Graph. The orchestration is a deterministic Python loop around the
two agents.

## How a report run works

One run covers one tenant and one month. The Runtime is invoked with `{"tenant_id": "...", "period": "YYYY-MM"}`.

1. **Collect.** Six read-only Gateway tool calls. AgentCore Policy authorizes every call.
2. **Analyze (code).** Cost by service for the month and the month before, month-over-month change,
   top services and biggest movers, Savings Plans and Reserved Instance coverage, the AWS Compute
   Savings Plans purchase recommendation, idle resources (unattached EBS volumes, unassociated
   Elastic IPs, stopped instances), IAM hygiene (console users without MFA, access keys older than
   90 days), GuardDuty status and findings, AWS Health events. Every figure becomes an evidence record
   with source, derivation, and the SHA-256 of the raw data.
3. **Track.** Load last period's recommendations from AgentCore Memory and decide their status from
   fresh inventory: `done`, `partially_done`, `open`, or `manual` ("needs confirmation").
   Only removal actions can be proven by inventory.
4. **Advisor (Strands).** Writes prioritized recommendations (P1 to P3) with owner, due date, resource
   ids, evidence ids and action type.
5. **Writer (Strands).** Writes the customer report in Chinese. It may only refer to figures as
   `[[ev:<evidence_id>]]`. The renderer substitutes the stored value.
6. **Review (code).** Rules R1, R2, R5 to R11 (see below). A failure goes back to the Writer or the
   Advisor with the exact issue. At most 3 rounds.
7. **Store.** Report, token draft, evidence and job record go to S3. The status becomes "awaiting approval".
8. **Approve.** The TAM opens the report in the console. Every figure is clickable and shows its
   evidence record. Approval is bound to that version of the job record. A re-run voids it.

Unavailable data is declared and never estimated (for example AWS Health without Business Support).
Nothing destructive is executed: deletions are only recommended to the owner.

Reviewer rules in `src/msp_insight/review.py`:

| Rule | Check |
|---|---|
| R1 | No free-typed digits in the narrative. |
| R2 | Every token resolves to evidence of the same tenant and period. |
| R5 | Unavailable data sources are declared, nothing is estimated. |
| R6 | Customer wording: no internal terms, no raw API exception names. |
| R7 | Bedrock Guardrails on model input and output (credentials blocked). |
| R8 | Every recommendation has resource ids, owner, due date and valid evidence. |
| R9 | Claims need evidence in the same section (for example, a cost change cause needs the mover tokens; "anomalous" is never used). |
| R10 | Recommendation counts use the recommendation-count tokens. |
| R11 | Tokens are values, never citations. |

R3 and R4 from the original design are not implemented (roadmap).

## What is new since 2026-11-02

Before 2026-11-02 the team had a read-only collection script that customers ran in AWS CloudShell,
Word report templates, and an assistant workflow in Amazon Quick. There was no deployed service, no
automated review and no cross-month tracking. Everything in this repository was built during the
submission period (first commit 2026-12-03 00:21 Asia/Shanghai):

- the deployed AgentCore Runtime, Gateway, Policy engine, Memory and Guardrail;
- the evidence model, the deterministic analysis and the reviewer;
- the Advisor and Writer agents with structured output;
- cross-month recommendation tracking from live inventory;
- the web console with TAM approval, and the monthly schedule;
- the CloudFormation templates, deployment scripts and the customer onboarding template.

## Repository layout

| Path | Contents |
|---|---|
| `README.md` | This file. |
| `pyproject.toml` | Package metadata and dependencies (`strands-agents`, `bedrock-agentcore`, `boto3`, `pydantic`; `pytest` for development). |
| `.gitignore` | Ignores `.venv/`, `build/`, caches and local output. |
| `src/msp_insight/app.py` | AgentCore Runtime entry point (`BedrockAgentCoreApp`). |
| `src/msp_insight/pipeline.py` | Orchestration: analysis, tracking, Advisor, Writer, review loop. |
| `src/msp_insight/collectors.py` | Read-only collection (STS AssumeRole with ExternalId), raw bundle, offline loader for CloudShell output (`load_offline`, not exposed in the console). |
| `src/msp_insight/gateway_client.py` | MCP client for AgentCore Gateway with SigV4. |
| `src/msp_insight/tools_lambda.py` | Lambda handler behind the Gateway (target `CollectorTarget`). |
| `src/msp_insight/tenants.py` | Tenant registry in SSM Parameter Store. |
| `src/msp_insight/analysis.py` | Deterministic cost, idle-resource and security analysis. |
| `src/msp_insight/evidence.py` | Evidence model and store. |
| `src/msp_insight/agents.py` | Strands Advisor and Writer agents, Bedrock model and Guardrail setup. |
| `src/msp_insight/review.py` | Reviewer rules and report renderer. |
| `src/msp_insight/tracking.py` | Recommendation tracking (local JSON or AgentCore Memory). |
| `src/msp_insight/web_api.py` | Lambda behind the web console API (jobs, approval, masking, schedule). |
| `src/msp_insight/__init__.py` | Package marker. |
| `web/index.html`, `web/app.js`, `web/style.css` | Web console (vanilla JS, no third-party scripts). |
| `infra/platform.yaml` | Stack `msp-insight-platform`: data bucket and the Runtime execution role. |
| `infra/gateway.yaml` | Stack `msp-insight-gateway`: tools Lambda and the Gateway service role. |
| `infra/web.yaml` | Stack `msp-insight-web`: Cognito, HTTP API, API Lambda, CloudFront, monthly schedule. |
| `infra/tool_schema.json` | MCP tool schema of the seven Gateway tools. |
| `customer-onboarding/readonly-role.yaml` | Read-only role template that each customer deploys. |
| `policies/permit_readonly_tools.cedar.tmpl` | Cedar `permit` for the six read-only tools (in use). |
| `policies/tenant_binding.cedar.tmpl`, `policies/judge_demo_only.cedar.tmpl` | Draft Cedar policies, not enabled. |
| `policies/README.md` | Notes on the Policy design. |
| `scripts/deploy_stacks.sh` | Deploys the platform stack and a demo customer role and tenant. |
| `scripts/build_runtime_zip.sh` | Builds and uploads the Runtime zip, the tools Lambda zip and the web files. |
| `scripts/create_console_users.sh` | Creates the `tam` and `judge` console users. |
| `scripts/invoke.py` | Invokes the deployed Runtime for one tenant and month. |
| `scripts/policy_demo.py` | Shows the Gateway allowing a read tool and denying the write tool. |
| `scripts/run_local.py` | Runs the full pipeline locally against a real tenant. |
| `scripts/export_clean_repo.sh` | Exports a copy of the repository without `build/` in its history. |
| `tests/test_pipeline.py`, `tests/test_gateway_web.py` | 29 offline unit tests (no AWS calls). |
| `docs/DEPLOYMENT.md` | Step-by-step deployment procedure. |
| `docs/DEPLOYED_RESOURCES.md` | Inventory of the deployed resources and the teardown order. |
| `docs/architecture.png`, `docs/pipeline.png` (+ `.svg`) | Architecture diagram and one report run. |
| `docs/HLD_MSP_Insight_Agent.pdf` | High-level design document. |

## Prerequisites

- An AWS account owned by the MSP, with permission to create IAM roles, S3, Lambda, CloudFront,
  Cognito, API Gateway, EventBridge Scheduler, SSM, CloudFormation, Bedrock and AgentCore resources.
- A region that offers Amazon Bedrock AgentCore (the deployed system uses us-east-1).
- Amazon Bedrock model access for Claude Sonnet 4.6 (or the models you configure) in that account.
- [uv](https://docs.astral.sh/uv/) and Python 3.12.
- AWS CLI v2.
- For each customer: permission to deploy one CloudFormation template in the customer account.

## Deployment overview

[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) has the full ordered procedure. In short:

1. Deploy the platform stack (`scripts/deploy_stacks.sh`).
2. Build and upload the packages (`scripts/build_runtime_zip.sh`).
3. Create Memory and the Guardrail.
4. Deploy the gateway stack, then create the Gateway, the Lambda target, the policy engine and the
   permit policy, and attach the engine in ENFORCE mode.
5. Create the Runtime.
6. Deploy the web stack and create the console users (`scripts/create_console_users.sh`).
7. Onboard a customer (`customer-onboarding/readonly-role.yaml` and the tenant registry entry).
8. Verify with `scripts/invoke.py` and `scripts/policy_demo.py`.

The CloudFormation stacks and the shell scripts are the tested path. The AgentCore resources
(Memory, Guardrail, Runtime, Gateway, target, Policy) were created by hand in the deployed account.
The AWS CLI commands in `docs/DEPLOYMENT.md` were reconstructed from that deployed configuration
and have not been re-run end to end on a fresh account.

## Configuration

Environment variables read by the code in `src/`:

| Variable | Used by | Purpose |
|---|---|---|
| `AWS_REGION` | all components | Region for AWS clients. Default `us-east-1`. |
| `MSP_ADVISOR_MODEL_ID`, `MSP_WRITER_MODEL_ID` | agents | Bedrock model or inference profile id per agent. |
| `MSP_MODEL_ID` | agents | Fallback for both agents. There is no default model id in code. |
| `MSP_GUARDRAIL_ID`, `MSP_GUARDRAIL_VERSION` | agents | Guardrail attached to every model call. Version defaults to `DRAFT`. |
| `MSP_MEMORY_ID` | Runtime | AgentCore Memory id. Without it a local JSON tracker is used. |
| `MSP_GATEWAY_URL` | Runtime | Gateway MCP URL. Without it the Runtime assumes the customer role directly. |
| `MSP_BUCKET` | Runtime, API Lambda | Data bucket. Without it the Runtime returns the report in its response. |
| `MSP_RUNTIME_ARN` | API Lambda | Runtime to invoke for a report. |
| `MSP_USER_POOL_ID`, `MSP_USER_POOL_CLIENT_ID` | API Lambda | Cognito ids sent to the login form. |

The API Lambda variables are set by `infra/web.yaml`. The Runtime variables are set when the
Runtime is created (see `docs/DEPLOYMENT.md`).

Tenant configuration is in SSM Parameter Store, not in environment variables:
`/msp-insight/tenants/<tenant>` (JSON with `label`, `role_arn`, `region`, `linked_account`) and
`/msp-insight/tenants/<tenant>/external-id` (SecureString).

## Local development and tests

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv -e ".[dev]"
.venv/bin/python -m pytest -q
```

The 29 tests make no AWS calls. Importing `msp_insight.web_api` creates boto3 clients, which
resolves the default credential chain. If your default credentials come from `aws login`, install
`botocore[crt]` first (`uv pip install --python .venv "botocore[crt]"`).

To run the whole pipeline locally against a registered tenant (same code path as the Runtime,
outputs written to a local directory):

```bash
export MSP_ADVISOR_MODEL_ID=us.anthropic.claude-sonnet-4-6
export MSP_WRITER_MODEL_ID=us.anthropic.claude-sonnet-4-6
.venv/bin/python scripts/run_local.py <tenant> <YYYY-MM> <out-dir>
```

This needs AWS credentials that can read the tenant parameters in SSM, assume the customer role and
call the Bedrock model.

## Security notes

- Customer access is a read-only role per customer with an ExternalId per tenant. The ExternalId is
  an SSM SecureString. The tools Lambda and the Runtime may only assume roles named `MspInsightAgentReadOnly`.
- The Gateway accepts only IAM-signed requests. AgentCore Policy is default-deny and permits only the
  six read-only tools. The write tool is denied at the Gateway and the Lambda is not invoked. The
  Lambda also refuses it.
- Reviewer rule R2 rejects evidence from another tenant or period. Evidence and reports are stored
  per tenant and period prefix.
- A human approves every report. Approval is bound to the S3 version of the job record. A regenerated
  report must be approved again.
- Judges (Cognito group `judge`) see demo tenants only, cannot approve, and always get personal data
  (e-mail addresses, 12-digit account ids) masked by the API. TAM users can switch masking on.
- No secrets in code. Console passwords are generated by `scripts/create_console_users.sh` and
  stored only as SSM SecureString.
- The bucket has versioning, SSE and a TLS-only policy. CloudFront can read only `web/`.
- The console uses CSP `script-src 'self'`, loads no third-party code, and HTML-escapes model output.
- The Cedar policies for tenant binding and judge-only tenants (`policies/*.cedar.tmpl`) are drafts and
  are not enabled. Tenant scoping is enforced in the API and by the tenant registry today.

## Observability and cost

- Runtime traces go to Amazon CloudWatch through ADOT (service name `msp_insight_agent.DEFAULT`):
  spans for the invocation, each Strands agent, each model call (with token usage and cost), and the
  Memory and S3/SSM calls. The Runtime entry point must run under `opentelemetry-instrument`, or a
  direct code deployment emits no traces.
- Measured model cost for the November 2026 report (one review round, with cross-month tracking,
  from the trace): Advisor 8,195 input and 3,494 output tokens, $0.0847. Writer 11,656 input and
  6,527 output tokens, $0.1462. Total $0.23. The September 2026 report (no previous month) cost
  about $0.16. Each extra review round adds one Writer call.
- Measured run times for the demo tenant: 104.2 s end to end in the Runtime for November 2026
  (1 review round, includes collection through the Gateway); 75.6 s for September 2026. Earlier
  runs that needed 2 or 3 review rounds took 158.7 s and 220.6 s.
- Review time per report after the change has not been measured: [TBD: TAM review time for one report].

## Limitations

- The demo tenant is the MSP's own presales account, in the same AWS account as the platform. The
  cross-account role pattern is still used exactly as for a customer.
- AWS Health needs Business Support. It shows as unavailable in the demo.
- Customers in the AWS China partitions cannot use cross-account roles from a global-partition
  account. They need the offline bundle. The loader exists in code and is not exposed in the console.
- Reports are written in Chinese for Chinese customers. The console is in English.
- The tenant-binding Cedar policies are drafts.
- Orchestration is a deterministic Python loop, not Strands Graph.
- The baseline hours (3 hours per standard report) are team-reported.

## Teardown

[docs/DEPLOYED_RESOURCES.md](docs/DEPLOYED_RESOURCES.md) lists the resources of the deployed account and
the teardown order (delete the schedule first, empty the bucket including all versions before deleting
the platform stack).

## Sharing a clean copy

`scripts/export_clean_repo.sh <dest-dir>` clones this repository into `<dest-dir>` and removes the
`build/` directory (deployment packages committed early on) from every commit. With
`SCRUB_SED=<file>` it also rewrites test fixtures in every commit with a sed script kept outside the
repository. The source repository is not modified.
