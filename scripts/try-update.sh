#!/bin/bash
# Tries a newer Flight Review on a throwaway copy, and if every check passes,
# writes that version into cdk.json. The live site is not touched until you
# run: npm run deploy
#
# Usage: scripts/try-update.sh [commit]   (default: latest main)
set -euo pipefail
cd "$(dirname "$0")/.."
REGION=us-west-2
STACK=FlightReviewTest
CURRENT=$(python3 -c 'import json; print(json.load(open("cdk.json"))["context"]["flightReview"]["flightReviewCommit"])')
COMMIT=${1:-$(git ls-remote https://github.com/PX4/flight_review.git refs/heads/main | cut -f1)}
echo "current: $CURRENT"
echo "trying:  $COMMIT"
[ "$CURRENT" = "$COMMIT" ] && echo "(same version: this only tests the current setup)"

BUCKET=""
cleanup() {
  echo "removing the test copy..."
  aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK"
  aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK"
  case "$BUCKET" in flightreviewtest-*)
    aws s3api list-object-versions --region "$REGION" --bucket "$BUCKET" --output json |
      python3 -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}")
for v in (d.get("Versions") or []) + (d.get("DeleteMarkers") or []): print(v["Key"], v["VersionId"])' |
      while read -r key version; do
        aws s3api delete-object --region "$REGION" --bucket "$BUCKET" --key "$key" --version-id "$version" >/dev/null
      done
    aws s3 rb "s3://$BUCKET" ;;
  esac
}
trap cleanup EXIT

npm test
npx cdk deploy "$STACK" -c testCommit="$COMMIT" --require-approval never --progress events
out() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
BUCKET=$(out BackupBucket); URL=$(out Url); IP=$(out PublicIp)
echo "waiting for the copy to build (about 5 minutes)..."
for _ in $(seq 120); do
  [ "$(curl -sk -o /dev/null -w '%{http_code}' --max-time 5 --resolve "${URL#https://}:443:$IP" "$URL/browse")" = 200 ] && break
  sleep 8
done
scripts/smoke-test.sh "$STACK"
sed -i '' "s/$CURRENT/$COMMIT/" cdk.json
echo "All checks passed. To update the live site (about 5 minutes of downtime): npm run deploy"
