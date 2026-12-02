# MSP Insight Agent

Evidence-backed monthly AWS service reports for MSPs, built on **Amazon Bedrock AgentCore**
and **Strands Agents**. AWS MSP AI Hackathon, Track 1: Run Your MSP Better.

> Status: skeleton (2026-12-03). Deterministic core and tests run locally; AWS deployment
> (CDK, Gateway, Policy, Memory, Web console) is next.

## How it works

```
Collector (code) -> Cost / Security analysis (code, evidence) -> Advisor (Strands agent)
  -> Writer (Strands agent) -> Reviewer R1-R8 (code) --fail--> Writer / Advisor (max 3 rounds)
  -> awaiting TAM approval
```

- **Numbers are computed by code, never typed by the model.** Agents cite figures as
  `[[ev:<evidence_id>]]`; the renderer substitutes the stored value.
- **Every figure is traceable** to an evidence record (API, request, raw-data hash, derivation).
- **Unavailable data is declared, never estimated** (e.g. Health API without Business Support).
- **Recommendation tracking across months** is decided from inventory data
  (a recommended volume that no longer exists is `done`), stored in AgentCore Memory.

## Layout

| Path | Contents |
|---|---|
| `src/msp_insight/collectors.py` | Online (STS AssumeRole + ExternalId) and offline (CloudShell zip) collection |
| `src/msp_insight/analysis.py` | Deterministic cost, idle-resource and security analysis |
| `src/msp_insight/evidence.py` | Evidence model and store |
| `src/msp_insight/agents.py` | Strands Advisor (structured output) and Writer |
| `src/msp_insight/review.py` | Reviewer rules R1-R8 and renderer |
| `src/msp_insight/tracking.py` | Recommendation tracking (local / AgentCore Memory) |
| `src/msp_insight/pipeline.py` | Orchestration with review loop |
| `src/msp_insight/app.py` | AgentCore Runtime entrypoint (`BedrockAgentCoreApp`) |
| `policies/` | AgentCore Policy (Cedar) templates |
| `customer-onboarding/readonly-role.yaml` | Least-privilege read-only role for customer accounts |
| `tests/` | Offline tests (no AWS calls) |

## Local development

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv -e ".[dev]"
.venv/bin/python -m pytest -q
```

## Configuration

| Variable | Purpose |
|---|---|
| `MSP_MODEL_ID` | Bedrock model id available in the target region (no default on purpose) |
| `AWS_REGION` | Target region |
| `MSP_MEMORY_ID` | AgentCore Memory id; local JSON tracker is used when unset |
| `MSP_GUARDRAIL_ID` / `MSP_GUARDRAIL_VERSION` | Bedrock Guardrails (rule R7) |
