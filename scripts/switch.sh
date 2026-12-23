#!/bin/bash
# Kill switch: turns the site off or back on. Nothing is deleted.
# Usage: scripts/switch.sh off|on [stack]
set -euo pipefail
STACK=${2:-FlightReview}; REGION=us-west-2
out() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
ID=$(out InstanceId)
case "${1:-}" in
  off)
    aws ec2 stop-instances --region "$REGION" --instance-ids "$ID" >/dev/null
    echo "Turning off..."
    aws ec2 wait instance-stopped --region "$REGION" --instance-ids "$ID"
    echo "The site is off. Turn it back on with: scripts/switch.sh on" ;;
  on)
    aws ec2 start-instances --region "$REGION" --instance-ids "$ID" >/dev/null
    URL=$(out Url); IP=$(out PublicIp)
    echo "Turning on..."
    for _ in $(seq 40); do
      [ "$(curl -sk -o /dev/null -w '%{http_code}' --max-time 5 --resolve "${URL#https://}:443:$IP" "$URL/browse")" = 200 ] &&
        { echo "The site is on: $URL"; exit 0; }
      sleep 5
    done
    echo "It was started but isn't answering yet: $URL" >&2; exit 1 ;;
  *) echo "Usage: scripts/switch.sh off|on [stack]" >&2; exit 1 ;;
esac
