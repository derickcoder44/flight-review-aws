#!/bin/bash
# Stores the Cesium ion token from the macOS clipboard and loads it on the server.
# The token is never printed or passed on a command line.
set -euo pipefail
REGION=us-west-2
PARAM=/flight-review/cesium-token

TOKEN=$(pbpaste | tr -d '[:space:]')
if ! [[ "$TOKEN" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]]; then
  echo "The clipboard doesn't hold a Cesium token. Copy it from https://ion.cesium.com/tokens and run this again." >&2
  exit 1
fi

INPUT=$(mktemp)
trap 'rm -f "$INPUT"' EXIT
printf '{"Name":"%s","Type":"SecureString","Overwrite":true,"Value":"%s"}' "$PARAM" "$TOKEN" > "$INPUT"
aws ssm put-parameter --region "$REGION" --cli-input-json "file://$INPUT" >/dev/null
echo "Token stored."

INSTANCE=$(aws cloudformation describe-stacks --region "$REGION" --stack-name FlightReview \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
CMD=$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE" \
  --document-name AWS-RunShellScript \
  --parameters 'commands=["/usr/local/bin/flight-review-load-token"]' \
  --query Command.CommandId --output text)
aws ssm wait command-executed --region "$REGION" --command-id "$CMD" --instance-id "$INSTANCE"
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$INSTANCE" \
  --query StandardOutputContent --output text
