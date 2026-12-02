"""Run the full pipeline locally against a real tenant (same code path as the Runtime),
writing outputs to a local directory instead of S3. For prompt iteration and measurement.

Usage: python scripts/run_local.py <tenant_id> <period> <out_dir>
Env:   MSP_ADVISOR_MODEL_ID, MSP_WRITER_MODEL_ID (required), AWS_REGION (default us-east-1)
"""

import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", os.environ["AWS_REGION"])

from msp_insight.tenants import load_tenant  # noqa: E402
from msp_insight.collectors import assume_customer_session, collect_online  # noqa: E402
from msp_insight.pipeline import run_report  # noqa: E402
from msp_insight.tracking import LocalTracker  # noqa: E402


def main() -> None:
    tenant, period, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    out.mkdir(parents=True, exist_ok=True)
    cfg, ext = load_tenant(tenant)
    t0 = time.monotonic()
    session = assume_customer_session(cfg["role_arn"], ext, f"msp-insight-local-{tenant}", cfg.get("region"))
    bundle = collect_online(session, tenant, period, linked_account=cfg.get("linked_account"))
    t_collect = round(time.monotonic() - t0, 1)
    job = run_report(bundle, LocalTracker(out), cfg.get("label", tenant), out)
    (out / f"report-{tenant}-{period}.md").write_text(job.report_markdown)
    summary = {"status": job.status, "rounds": job.rounds, "collect_s": t_collect, "timings_ms": job.timings_ms,
               "review_history": job.review_history, "unavailable": job.analysis.unavailable,
               "recommendations": [asdict(r) for r in job.recommendations]}
    (out / f"job-{tenant}-{period}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print(json.dumps({k: summary[k] for k in ("status", "rounds", "collect_s", "timings_ms")}, indent=1))
    for h in job.review_history:
        print(f"round {h['round']}: passed={h['passed']}")
        for i in h["issues"]:
            print("   ", i["rule"], i["detail"][:160])


if __name__ == "__main__":
    main()
