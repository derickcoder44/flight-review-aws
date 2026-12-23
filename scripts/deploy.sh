#!/bin/bash
# Unit tests, a fresh backup, then deploy the live site, then the integration
# test against it.
set -euo pipefail
cd "$(dirname "$0")/.."
npm test
out() {
  aws cloudformation describe-stacks --region us-west-2 --stack-name FlightReview \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

# Deploying can replace the server, so save anything newer than the hourly backup.
OLD=$(out InstanceId 2>/dev/null || true)
if [ -n "$OLD" ]; then
  id=$(aws ssm send-command --region us-west-2 --instance-ids "$OLD" --document-name AWS-RunShellScript \
    --parameters 'commands=["systemctl start flight-review-backup.service"]' --query Command.CommandId --output text)
  aws ssm wait command-executed --region us-west-2 --command-id "$id" --instance-id "$OLD" ||
    { echo "The backup failed, so nothing was deployed."; exit 1; }
  echo "backed up"
  # The new server reuses the HTTPS certificates; asking for new ones every
  # time runs into Let's Encrypt's limit of 5 a week.
  id=$(aws ssm send-command --region us-west-2 --instance-ids "$OLD" --document-name AWS-RunShellScript \
    --parameters "$(python3 -c 'import json; print(json.dumps({"commands": ["set -a; . /etc/flight-review.env\n" + open("server/save-certs.sh").read().split("\n", 1)[1]]}))')" \
    --query Command.CommandId --output text)
  aws ssm wait command-executed --region us-west-2 --command-id "$id" --instance-id "$OLD" ||
    { echo "Saving the certificates failed, so nothing was deployed."; exit 1; }
  echo "certificates saved"
fi

npx cdk deploy FlightReview --require-approval never --progress events
URL=$(out Url); IP=$(out PublicIp); INSTANCE=$(out InstanceId)
echo "waiting for the site (about 5 minutes if the server was replaced)..."
for _ in $(seq 120); do
  # A replaced server isn't ready until its first-boot setup has finished.
  id=$(aws ssm send-command --region us-west-2 --instance-ids "$INSTANCE" --document-name AWS-RunShellScript \
    --parameters 'commands=["cloud-init status"]' --query Command.CommandId --output text 2>/dev/null || true)
  sleep 6
  STATUS=$([ -n "$id" ] && aws ssm get-command-invocation --region us-west-2 --command-id "$id" \
    --instance-id "$INSTANCE" --query StandardOutputContent --output text 2>/dev/null || true)
  case "$STATUS" in
    *done*) [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 --resolve "${URL#https://}:443:$IP" "$URL/browse")" = 200 ] && break ;;
    *error*) echo "server setup failed; see /var/log/flight-review-setup.log on $INSTANCE"; exit 1 ;;
  esac
done
if ! scripts/smoke-test.sh FlightReview --live; then
  echo "The deploy went out but the integration test FAILED. To go back, undo the change and run this again."
  exit 1
fi
echo "Deployed and tested: $URL"
