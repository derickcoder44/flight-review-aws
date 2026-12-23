#!/bin/bash
# Saves Caddy's certificates and keys to the private, encrypted backup bucket,
# so the next server can use them. Does nothing until there is a certificate.
set -euo pipefail
cd /opt/caddy
[ -n "$(find data -name '*.crt' -print -quit)" ] || exit 0
umask 077
FILE=$(mktemp); trap 'rm -f "$FILE"' EXIT
tar -czf "$FILE" --exclude='data/caddy/locks' data
aws s3 cp "$FILE" "s3://$BACKUP_BUCKET/caddy/data.tgz" --only-show-errors
echo "certificates saved"
