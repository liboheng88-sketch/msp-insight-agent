# Deployed resources (presales account 577823079867, us-east-1)

All resources carry the tags `name=hackthon`, `owner=liboheng` (CloudFormation stacks add `project=msp-insight-agent`).

| Component | Identifier |
|---|---|
| Stack: platform (data bucket, Runtime role) | `msp-insight-platform` |
| Stack: demo customer read-only role | `msp-insight-customer-demo-a` → role `MspInsightAgentReadOnly` |
| Stack: Gateway tools Lambda + Gateway role | `msp-insight-gateway` → Lambda `msp-insight-tools` |
| Stack: web console | `msp-insight-web` → Lambda `msp-insight-api`, HTTP API `msp-insight-api`, CloudFront `E10M2BH2CCOH9Z`, Cognito pool `us-east-1_lV8cGIJOS`, schedule `msp-insight-monthly-reports` |
| Data bucket | `msp-insight-577823079867-use1` (`artifacts/`, `web/`, `reports/`, `evidence/`, `jobs/`) |
| AgentCore Runtime | `msp_insight_agent-3B7LBzEmSr` (version 11: Gateway collection, Guardrail `xbfb5idnbsvx` v1, entry point `opentelemetry-instrument main.py` for AgentCore Observability, job record carries start/finish/elapsed) |
| AgentCore Memory | `msp_insight_memory-J56Elc5RYL` |
| AgentCore Gateway | `msp-insight-gateway-idrosovvmq` (MCP, AWS_IAM inbound auth), target `CollectorTarget` (`1KBKMJY1DS`) |
| AgentCore Policy engine | `msp_insight_policy_engine-u5zw3cip6v`, ENFORCE; active policy `permit_readonly_tools_v2-ijkownmpyk` (failed draft `permit_readonly_tools-pz3cuksx6l` is inert) |
| Bedrock Guardrail | `xbfb5idnbsvx` version `1` (blocks AWS access keys, secret keys, passwords) |
| Console | https://d841kjrrijgq3.cloudfront.net |
| Console users | tam `liboheng@bosicloud.com`, judge `judge@msp-insight-demo.example`; passwords in SSM `/msp-insight/console/{tam,judge}-password` |
| Tenant config | SSM `/msp-insight/tenants/demo-a` (+ `/external-id` SecureString) |
| Models | Advisor and Writer: `us.anthropic.claude-sonnet-4-6` |

## Teardown (after judging ends 2027-01-22)

Run by a person, in this order:

```bash
aws scheduler delete-schedule --region us-east-1 --name msp-insight-monthly-reports   # stops monthly runs first
aws cloudformation delete-stack --region us-east-1 --stack-name msp-insight-web
aws bedrock-agentcore-control delete-agent-runtime --region us-east-1 --agent-runtime-id msp_insight_agent-3B7LBzEmSr
aws bedrock-agentcore-control delete-gateway-target --region us-east-1 --gateway-identifier msp-insight-gateway-idrosovvmq --target-id 1KBKMJY1DS
aws bedrock-agentcore-control delete-gateway --region us-east-1 --gateway-identifier msp-insight-gateway-idrosovvmq
aws bedrock-agentcore-control delete-policy-engine --region us-east-1 --policy-engine-id msp_insight_policy_engine-u5zw3cip6v
aws bedrock-agentcore-control delete-memory --region us-east-1 --memory-id msp_insight_memory-J56Elc5RYL
aws bedrock delete-guardrail --region us-east-1 --guardrail-identifier xbfb5idnbsvx
aws cloudformation delete-stack --region us-east-1 --stack-name msp-insight-gateway
aws cloudformation delete-stack --region us-east-1 --stack-name msp-insight-customer-demo-a
# the platform stack's bucket must be emptied (all versions) before its stack can be deleted
```

(The schedule is part of the web stack; deleting the stack also removes it. The explicit first line only makes the order obvious.)
