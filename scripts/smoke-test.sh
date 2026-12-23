#!/bin/bash
# Checks a deployed copy end to end: pages, password, upload, plots, moving a
# log to S3 and back, deleting. It uploads one log and deletes it again.
#
# Usage: scripts/smoke-test.sh <stack> [--live]
# With --live only the test's own log is taken off the disk. Without it, the
# disk is made to look full, which moves every log to S3.
set -euo pipefail
STACK=${1:?stack name}
MODE=${2:-}
ULG=$(cd "$(dirname "$0")/.." && pwd)/test/fixtures/flight.ulg
REGION=us-west-2

out() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
URL=$(out Url); INSTANCE=$(out InstanceId); BUCKET=$(out BackupBucket); IP=$(out PublicIp)
HOST=${URL#https://}
TRUST=(-k); [ "$MODE" != --live ] || TRUST=(-s)  # copies use test certificates
req() { curl -s "${TRUST[@]}" --max-time 120 --resolve "$HOST:443:$IP" "$@"; }
code() { req -o /dev/null -w '%{http_code}' "$@"; }
on_server() {
  local id
  id=$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE" --document-name AWS-RunShellScript \
    --parameters "$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]]}))' "$1")" \
    --query Command.CommandId --output text)
  aws ssm wait command-executed --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" 2>/dev/null || true
  aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" \
    --query StandardOutputContent --output text
}
FAILED=0
check() { if [ "$2" = "$3" ]; then echo "ok    $1"; else echo "FAIL  $1 (expected $2, got $3)"; FAILED=1; fi; }

# The upload login goes through a private file, not the command line.
AUTH=$(mktemp); JAR=$(mktemp); FINISHED=""
# If the script dies partway, that is a failure: macOS's bash can otherwise
# exit with 0 after an error.
finish() {
  rm -f "$AUTH" "$JAR"
  [ -n "$FINISHED" ] || { echo "FAIL  the test stopped before the end"; exit 1; }
}
trap finish EXIT
printf 'user = "flight:%s"\n' "$(aws ssm get-parameter --region "$REGION" --name /flight-review/upload-password \
  --with-decryption --query Parameter.Value --output text)" > "$AUTH"

check "home page goes to the log list" 302 "$(code "$URL/")"
for page in /browse "/plot_app?stats=1"; do check "page $page" 200 "$(code "$URL$page")"; done
case "$(code "$URL/upload")" in 401|403) R=closed ;; *) R=open ;; esac
check "upload page is closed to bots" closed "$R"
case "$(code -F "filearg=@$ULG" "$URL/upload")" in 401|403) R=closed ;; *) R=open ;; esac
check "uploading directly is closed to bots" closed "$R"
check "uploading through the home page does nothing" 302 "$(code -F "filearg=@$ULG" "$URL/")"
for path in /browse /error_label /anything; do
  case "$(code -d x=1 "$URL$path")" in 401|403) R=closed ;; *) R=open ;; esac
  check "sending data to $path is closed to bots" closed "$R"
done
check "deleting needs the password" 401 "$(code "$URL/edit_entry?action=delete&log=x&token=x")"
check "the app can't get the server's AWS credentials" blocked "$(on_server "docker exec -i flight_review_app python3 - <<'PY'
import urllib.request
r = urllib.request.Request('http://169.254.169.254/latest/api/token', method='PUT', headers={'X-aws-ec2-metadata-token-ttl-seconds': '60'})
try:
    urllib.request.urlopen(r, timeout=5).read(); print('reachable')
except OSError:
    print('blocked')
PY")"
check "upload page with the password" 200 "$(code -K "$AUTH" "$URL/upload")"

# An ID that names the right repository but isn't signed by GitHub.
FAKE=$(python3 -c '
import base64, json, sys, time
b = lambda x: base64.urlsafe_b64encode(x).decode().rstrip("=")
kid = "38826b17-6a30-5f9b-b169-8beb8202f723"
claims = {"iss": "https://token.actions.githubusercontent.com", "aud": sys.argv[1], "nbf": 0, "exp": time.time() + 600,
          "repository": "harelab-ucsc/px4-preflight-demo", "repository_id": "1226915293"}
print(b(json.dumps({"alg": "RS256", "kid": kid}).encode()) + "." + b(json.dumps(claims).encode()) + "." + b(b"x" * 256))' "$URL")
check "a forged GitHub ID is refused" 401 "$(code -H "Authorization: Bearer $FAKE" -F "filearg=@$ULG" "$URL/upload")"

LOG=$(req -K "$AUTH" -H "X-Upload-Repo: someone/else" --form-string description=smoke-test --form-string email= --form-string type=personal \
  --form-string source=CI --form-string redirect=false -F "filearg=@$ULG" "$URL/upload" |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["url"].split("log=")[1])')
echo "      uploaded $LOG"
UPLOADED=$SECONDS
check "plot page" 200 "$(code "$URL/plot_app?log=$LOG")"
check "a repository name can't be faked" 0 "$(req "$URL/plot_app?log=$LOG" | grep -c "someone/else" || true)"
check "3D page" 200 "$(code "$URL/3d?log=$LOG")"

if [ "$MODE" != --live ]; then
  # Cloudflare's published test keys: one secret always passes, one always fails.
  gate_keys() {
    on_server "mkdir -p /etc/systemd/system/upload-gate.service.d
      printf '[Service]\nEnvironment=TURNSTILE_SITE_KEY=1x00000000000000000000AA TURNSTILE_SECRET=$1 ${2:-}\n' > /etc/systemd/system/upload-gate.service.d/test.conf
      systemctl daemon-reload; systemctl restart upload-gate; sleep 6" >/dev/null
  }
  pass() { code -c "$JAR" -d cf-turnstile-response=XXXX.DUMMY.TOKEN.XXXX "$URL/upload-check"; }
  gate_keys 2x0000000000000000000000000000000AA
  check "failing the bot check is refused" 403 "$(pass)"
  gate_keys 1x0000000000000000000000000000000AA
  check "a pass from another website is refused" 403 "$(pass)"
  # The test keys always answer for example.com and name no action.
  gate_keys 1x0000000000000000000000000000000AA "SITE_HOST=example.com TURNSTILE_ACTION="
  check "bot check page is shown" 1 "$(req "$URL/upload" | grep -c 'class="cf-turnstile"')"
  check "passing the bot check is accepted" 303 "$(pass)"
  check "upload page opens after passing" 200 "$(code -b "$JAR" "$URL/upload")"
  gate_keys 1x0000000000000000000000000000000AA MONTHLY_UPLOAD_GB=0
  check "uploads stop at the monthly limit" 429 "$(code -K "$AUTH" -F "filearg=@$ULG" "$URL/upload")"
  on_server "rm -r /etc/systemd/system/upload-gate.service.d; systemctl daemon-reload; systemctl restart upload-gate" >/dev/null
fi

FILE=/opt/flight_review_data/log_files/$LOG.ulg
PLOTS="docker exec -i flight_review_app python3 - $LOG 2>/dev/null <<'PY'
import sys
from bokeh.client import pull_session
from bokeh.models import Plot
s = pull_session(url='http://127.0.0.1:5006/plot_app', arguments={'log': sys.argv[1]})
n = len(list(s.document.select({'type': Plot})))
print('plots' if n > 10 else 'only %d plots' % n)
PY"
check "charts are built" plots "$(on_server "$PLOTS")"

SUM=$(shasum -a 256 "$ULG" | cut -d' ' -f1)
if [ "$MODE" = --live ]; then
  check "log is backed up and taken off the disk" moved "$(on_server "
    systemctl start flight-review-backup && rm $FILE && echo moved")"
else
  # Wait out the rest of the keeper's 2-minute minimum age, then run one keeper pass that
  # wants more free space than exists.
  LEFT=$((UPLOADED + 125 - SECONDS)); [ $LEFT -le 0 ] || sleep $LEFT
  check "log moves to S3 when space is short" moved "$(on_server "
  mkdir -p /etc/systemd/system/log-keeper.service.d
  printf '[Service]\nEnvironment=MIN_FREE_MB=999999\n' > /etc/systemd/system/log-keeper.service.d/test.conf
  systemctl daemon-reload; systemctl restart log-keeper
  for i in \$(seq 20); do [ -e $FILE ] || break; sleep 2; done
  rm -r /etc/systemd/system/log-keeper.service.d; systemctl daemon-reload; systemctl restart log-keeper; sleep 1
  [ -e $FILE ] && echo 'still on disk' || echo moved")"
fi
check "moved log is in S3" "$(wc -c < "$ULG" | tr -d ' ')" \
  "$(aws s3api head-object --region "$REGION" --bucket "$BUCKET" --key "data/log_files/$LOG.ulg" --query ContentLength --output text)"
check "moved log opens again" 200 "$(code "$URL/plot_app?log=$LOG")"
check "downloads are sent in pieces" 1 "$(req -o /dev/null -D - "$URL/download?log=$LOG" | grep -ci '^x-sent-in-pieces')"
check "download is identical" "$SUM" "$(req "$URL/download?log=$LOG" | shasum -a 256 | cut -d' ' -f1)"
check "HTTPS certificates are saved for the next server" ok "$(on_server '. /etc/flight-review.env; export BACKUP_BUCKET
  systemctl start save-certs && aws s3 cp s3://$BACKUP_BUCKET/caddy/data.tgz - | tar -tz | grep -q "\.key$" && echo ok')"
check "backup runs" ok "$(on_server 'systemctl start flight-review-backup && echo ok')"

TOKEN=$(on_server "docker exec flight_review_app sqlite3 /opt/data/logs.sqlite \"select Token from Logs where Id='$LOG'\"")
req -K "$AUTH" -o /dev/null "$URL/edit_entry?action=delete&log=$LOG&token=$TOKEN&confirm=1" || true
check "deleted log stays gone" 404 "$(code "$URL/download?log=$LOG")"
if [ "$MODE" != --live ]; then
  SWITCH=$(dirname "$0")/switch.sh
  # Set off the 200 GB alarm by hand; AWS then has to stop the server itself.
  aws cloudwatch set-alarm-state --region "$REGION" --alarm-name "$(out TrafficStopAlarm)" \
    --state-value ALARM --state-reason "integration test"
  STATE=""
  for _ in $(seq 40); do
    STATE=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE" \
      --query 'Reservations[0].Instances[0].State.Name' --output text)
    case "$STATE" in stopping|stopped) STATE=stopping; break ;; esac
    sleep 3
  done
  check "the traffic alarm turns the server off" stopping "$STATE"
  "$SWITCH" off "$STACK" >/dev/null
  check "kill switch turns the site off" 000 "$(curl -sk -o /dev/null -w '%{http_code}' --max-time 8 --resolve "$HOST:443:$IP" "$URL/browse" || true)"
  check "and back on" on "$("$SWITCH" on "$STACK" >/dev/null && echo on || echo off)"
  case "$(code -F "filearg=@$ULG" "$URL/upload")" in 401|403) R=closed ;; *) R=open ;; esac
  check "uploads are still closed to bots after that" closed "$R"
fi
FINISHED=1
exit $FAILED
