# AgentCore Policy (Cedar)

Attached to the AgentCore Gateway in **ENFORCE** mode. With a policy engine in enforce
mode every tool call is denied unless a policy permits it, and any matching `forbid`
wins. Reference: [Getting started with Policy in AgentCore](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-getting-started.html).

Rules from the design doc (section 7.6):

| File | Rule | Status |
|---|---|---|
| `permit_readonly_tools.cedar.tmpl` | Allow only the read-only collection tools | ready; fill `<gateway-arn>` after first deploy |
| `tenant_binding.cedar.tmpl` | Tool argument `tenant_id` must match the caller's tenant claim | **draft**: confirm how OAuth claims are exposed to Cedar (`principal` tags vs. `context`) before use |
| `judge_demo_only.cedar.tmpl` | `judge` role may only use `demo-*` tenants | **draft**: same dependency as above |

Notes from the docs:

- A policy that names an action must name a specific gateway ARN; wildcard resources are rejected.
  Add policies after the first deploy creates the gateway.
- One statement per file; add each as a separate policy.
- Action names are `<TargetName>___<tool_name>`.
- Test with `agentcore invoke --gateway ... tools/call` and confirm a write-style or cross-tenant
  call is denied (this is filmed for the demo video).
