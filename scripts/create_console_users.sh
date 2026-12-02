#!/usr/bin/env bash
# Create the two console users (run this yourself in a local terminal).
#   tam   : full access, can approve           -> TAM_EMAIL (default liboheng@bosicloud.com)
#   judge : demo tenants only, cannot approve  -> judge@msp-insight-demo.example
# Passwords are generated here, set as permanent, and stored as SSM SecureString:
#   /msp-insight/console/tam-password, /msp-insight/console/judge-password
# Read one back later with:
#   aws ssm get-parameter --region us-east-1 --name /msp-insight/console/judge-password --with-decryption --query Parameter.Value --output text
set -euo pipefail
REGION="${REGION:-us-east-1}"
POOL="${POOL:-us-east-1_lV8cGIJOS}"
TAM_EMAIL="${TAM_EMAIL:-liboheng@bosicloud.com}"
JUDGE_EMAIL="${JUDGE_EMAIL:-judge@msp-insight-demo.example}"

make_password() { python3 -c 'import secrets,string; a=string.ascii_letters+string.digits; print("Mi"+"".join(secrets.choice(a) for _ in range(14))+"7x")'; }

for pair in "tam:$TAM_EMAIL" "judge:$JUDGE_EMAIL"; do
  grp=${pair%%:*}; email=${pair#*:}
  if ! aws cognito-idp admin-get-user --region "$REGION" --user-pool-id "$POOL" --username "$email" >/dev/null 2>&1; then
    aws cognito-idp admin-create-user --region "$REGION" --user-pool-id "$POOL" --username "$email" \
      --user-attributes Name=email,Value="$email" Name=email_verified,Value=true --message-action SUPPRESS >/dev/null
  fi
  pw="$(make_password)"
  aws cognito-idp admin-set-user-password --region "$REGION" --user-pool-id "$POOL" --username "$email" \
    --password "$pw" --permanent
  aws cognito-idp admin-add-user-to-group --region "$REGION" --user-pool-id "$POOL" --username "$email" --group-name "$grp"
  aws ssm put-parameter --region "$REGION" --name "/msp-insight/console/$grp-password" --type SecureString \
    --value "$pw" --overwrite >/dev/null
  aws ssm add-tags-to-resource --region "$REGION" --resource-type Parameter \
    --resource-id "/msp-insight/console/$grp-password" --tags Key=name,Value=hackthon Key=owner,Value=liboheng
  unset pw
  echo "$grp user ready: $email (password in /msp-insight/console/$grp-password)"
done
