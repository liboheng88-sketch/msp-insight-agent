#!/usr/bin/env bash
# Build deployment packages and upload them to S3 (run on the developer machine):
#   1. AgentCore Runtime code package (linux/arm64, Python 3.12, with dependencies)
#   2. Gateway tools Lambda package (our code only; boto3 comes with the Lambda runtime)
#   3. Web console static files (web/), if present
set -euo pipefail
cd "$(dirname "$0")/.."
REGION="${REGION:-us-east-1}"
BUCKET="${BUCKET:?set BUCKET}"
STAMP="$(date +%Y%m%d%H%M%S)"

put() {  # retry on the transient TLS errors seen on this network
  local i
  for i in 1 2 3 4 5; do aws s3 cp --region "$REGION" "$@" --only-show-errors && return 0; sleep $((i * 3)); done
  return 1
}

# 1. runtime
OUT=build/runtime
rm -rf "$OUT" build/runtime.zip && mkdir -p "$OUT"
uv pip install --quiet --target "$OUT" --python-platform aarch64-manylinux2014 --python-version 3.12 \
  --only-binary=:all: "strands-agents>=1.68" "bedrock-agentcore>=1.30" "boto3>=1.44" "pydantic>=2" \
  "aws-opentelemetry-distro>=0.10"
cp -R src/msp_insight "$OUT/"
printf 'from msp_insight.app import app\n\nif __name__ == "__main__":\n    app.run()\n' > "$OUT/main.py"
find "$OUT" -name "__pycache__" -type d -prune -exec rm -rf {} +
(cd "$OUT" && zip -qr ../runtime.zip .)
put build/runtime.zip "s3://$BUCKET/artifacts/runtime-$STAMP.zip"

# 2. tools lambda
rm -rf build/tools build/tools.zip && mkdir -p build/tools
cp -R src/msp_insight build/tools/
find build/tools -name "__pycache__" -type d -prune -exec rm -rf {} +
(cd build/tools && zip -qr ../tools.zip .)
put build/tools.zip "s3://$BUCKET/artifacts/tools-$STAMP.zip"

# 3. web console
if [ -d web ]; then
  put web/ "s3://$BUCKET/web/" --recursive --exclude ".*"
fi

echo "RUNTIME=artifacts/runtime-$STAMP.zip"
echo "TOOLS=artifacts/tools-$STAMP.zip"
[ -d web ] && echo "WEB=s3://$BUCKET/web/"
