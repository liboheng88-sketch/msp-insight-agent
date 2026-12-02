#!/usr/bin/env bash
# Deploy the MSP-side platform stack and a demo "customer" read-only role stack.
# All resources carry the tags required by the presales account.
set -euo pipefail
cd "$(dirname "$0")/.."

REGION="${REGION:-us-east-1}"
TAGS=(name=hackthon owner=liboheng project=msp-insight-agent)
TENANT="${TENANT:-demo-a}"

retry() {  # transient SSL EOF errors seen on this network
  local i out
  for i in 1 2 3 4 5; do
    if out=$("$@" 2>&1); then echo "$out"; return 0; fi
    if grep -q -E "SSL validation failed|Could not connect|EOF occurred" <<<"$out"; then sleep $((i * 3)); continue; fi
    if grep -q "No changes to deploy" <<<"$out"; then echo "$out"; return 0; fi
    echo "$out" >&2; return 1
  done
  echo "$out" >&2; return 1
}

ACCOUNT=$(retry aws sts get-caller-identity --region "$REGION" --query Account --output text)
echo "account=$ACCOUNT region=$REGION"

echo "== platform stack"
retry aws cloudformation deploy --region "$REGION" --stack-name msp-insight-platform \
  --template-file infra/platform.yaml --capabilities CAPABILITY_NAMED_IAM --tags "${TAGS[@]}" --no-fail-on-empty-changeset

echo "== demo customer read-only role ($TENANT, same account)"
PARAM="/msp-insight/tenants/$TENANT/external-id"
if ! retry aws ssm get-parameter --region "$REGION" --name "$PARAM" >/dev/null 2>&1; then
  EXT=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  retry aws ssm put-parameter --region "$REGION" --name "$PARAM" --type SecureString --value "$EXT" \
    --tags Key=name,Value=hackthon Key=owner,Value=liboheng >/dev/null
fi
EXT=$(retry aws ssm get-parameter --region "$REGION" --name "$PARAM" --with-decryption --query Parameter.Value --output text)
retry aws cloudformation deploy --region "$REGION" --stack-name "msp-insight-customer-$TENANT" \
  --template-file customer-onboarding/readonly-role.yaml --capabilities CAPABILITY_NAMED_IAM --tags "${TAGS[@]}" \
  --parameter-overrides MspAccountId="$ACCOUNT" ExternalId="$EXT" IncludeCostExplorer=true --no-fail-on-empty-changeset
unset EXT

ROLE_ARN=$(retry aws cloudformation describe-stacks --region "$REGION" --stack-name "msp-insight-customer-$TENANT" \
  --query "Stacks[0].Outputs[?OutputKey=='RoleArn'].OutputValue" --output text)
CFG=$(python3 -c "import json,sys; print(json.dumps({'label':'Demo Customer A (internal presales account)','role_arn':sys.argv[1],'region':'$REGION','linked_account':None}))" "$ROLE_ARN")
retry aws ssm put-parameter --region "$REGION" --name "/msp-insight/tenants/$TENANT" --type String --value "$CFG" --overwrite >/dev/null
retry aws ssm add-tags-to-resource --region "$REGION" --resource-type Parameter --resource-id "/msp-insight/tenants/$TENANT" \
  --tags Key=name,Value=hackthon Key=owner,Value=liboheng >/dev/null

echo "== outputs"
retry aws cloudformation describe-stacks --region "$REGION" --stack-name msp-insight-platform \
  --query "Stacks[0].Outputs" --output table
echo "tenant $TENANT role: $ROLE_ARN"
