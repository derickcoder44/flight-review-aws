#!/bin/bash
# Stores the Cloudflare Turnstile keys and turns the bot check on.
# Usage: copy the SECRET key, then: scripts/set-turnstile-keys.sh <site key>
# The secret is read from the clipboard and never printed.
set -euo pipefail
REGION=us-west-2
SITE=${1:?usage: copy the secret key, then run this with the site key}
SECRET=$(pbpaste | tr -d '[:space:]')
KEY='^[0-9]x[A-Za-z0-9_-]{20,}$'
[[ "$SITE" =~ $KEY ]] || { echo "That doesn't look like a Turnstile site key." >&2; exit 1; }
[[ "$SECRET" =~ $KEY ]] || { echo "The clipboard doesn't hold a Turnstile secret key. Copy it and run this again." >&2; exit 1; }
[ "$SITE" != "$SECRET" ] || { echo "The clipboard holds the site key. Copy the secret key and run this again." >&2; exit 1; }

# Ask Cloudflare about a made-up token: a good secret complains only about the token.
ANSWER=$(printf 'secret=%s&response=XXXX.DUMMY.TOKEN.XXXX' "$SECRET" |
  curl -sS --max-time 15 --data-binary @- https://challenges.cloudflare.com/turnstile/v0/siteverify)
case "$ANSWER" in
  *invalid-input-secret*) echo "Cloudflare doesn't recognise that secret key. Nothing was saved." >&2; exit 1 ;;
  *invalid-input-response*) echo "Cloudflare accepted the secret key." ;;
  *) echo "Couldn't check the key with Cloudflare. Nothing was saved." >&2; exit 1 ;;
esac

INPUT=$(mktemp); trap 'rm -f "$INPUT"' EXIT
put() {
  printf '{"Name":"/flight-review/%s","Type":"%s","Overwrite":true,"Value":"%s"}' "$1" "$2" "$3" > "$INPUT"
  aws ssm put-parameter --region "$REGION" --cli-input-json "file://$INPUT" >/dev/null
}
put turnstile-site-key String "$SITE"
put turnstile-secret SecureString "$SECRET"
echo "Keys stored."

INSTANCE=$(aws cloudformation describe-stacks --region "$REGION" --stack-name FlightReview \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
CMD=$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE" --document-name AWS-RunShellScript \
  --parameters 'commands=["systemctl restart upload-gate; sleep 8; journalctl -u upload-gate -n 1 -o cat --no-pager"]' \
  --query Command.CommandId --output text)
aws ssm wait command-executed --region "$REGION" --command-id "$CMD" --instance-id "$INSTANCE"
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$INSTANCE" \
  --query StandardOutputContent --output text
