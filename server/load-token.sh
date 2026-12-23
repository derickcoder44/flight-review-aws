#!/bin/bash
# Copies the optional Cesium ion token (3D view) from Parameter Store into the
# config. Also run by scripts/set-cesium-token.sh whenever the token changes.
set -euo pipefail
CONF=/opt/flight_review/config_user.ini
if ! TOKEN=$(aws ssm get-parameter --name /flight-review/cesium-token --with-decryption \
    --query Parameter.Value --output text 2>/dev/null); then
  TOKEN=""
fi
REST=$(grep -v '^cesium_api_key' "$CONF")
printf '%s\ncesium_api_key = %s\n' "$REST" "$TOKEN" > "$CONF"
if docker inspect flight_review_app >/dev/null 2>&1; then
  docker restart flight_review_app >/dev/null
fi
if [ -n "$TOKEN" ]; then echo "Cesium token loaded"; else echo "no Cesium token set"; fi
