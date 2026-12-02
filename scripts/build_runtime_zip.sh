#!/usr/bin/env bash
# Build the AgentCore Runtime code package (linux/arm64, Python 3.12) and upload it to S3.
set -euo pipefail
cd "$(dirname "$0")/.."
REGION="${REGION:-us-east-1}"
BUCKET="${BUCKET:?set BUCKET}"
OUT=build/runtime
rm -rf "$OUT" build/runtime.zip
mkdir -p "$OUT"

uv pip install --quiet --target "$OUT" --python-platform aarch64-manylinux2014 --python-version 3.12 \
  --only-binary=:all: "strands-agents>=1.68" "bedrock-agentcore>=1.30" "boto3>=1.44" "pydantic>=2" \
  "aws-opentelemetry-distro>=0.10"
cp -R src/msp_insight "$OUT/"
cat > "$OUT/main.py" <<'PY'
from msp_insight.app import app

if __name__ == "__main__":
    app.run()
PY
find "$OUT" -name "__pycache__" -type d -prune -exec rm -rf {} +
(cd "$OUT" && zip -qr ../runtime.zip .)
ls -lh build/runtime.zip | awk '{print "zip size:", $5}'

KEY="artifacts/runtime-$(date +%Y%m%d%H%M%S).zip"
for i in 1 2 3 4 5; do
  aws s3 cp --region "$REGION" build/runtime.zip "s3://$BUCKET/$KEY" --only-show-errors && break
  sleep $((i * 3))
done
echo "s3://$BUCKET/$KEY"
