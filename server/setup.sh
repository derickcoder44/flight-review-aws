#!/bin/bash
# First-boot setup: PX4 Flight Review behind Caddy (automatic HTTPS) on Amazon
# Linux 2023. Started by the instance's user data with DOMAIN, REDIRECT_DOMAINS,
# FR_COMMIT, BACKUP_BUCKET, MAX_UPLOAD_MB, MONTHLY_UPLOAD_GB
# and UPLOAD_REPOS set.
set -euxo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DATA_DIR=/opt/flight_review_data
APP_DIR=/opt/flight_review

# 2 GB swap: the instance has 1 GB RAM and the image build + log parsing need headroom.
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

dnf install -y docker git
systemctl enable --now docker
mkdir -p "$APP_DIR/sock" "$APP_DIR/gate" "$DATA_DIR/log_files" "$DATA_DIR/tmp" /opt/caddy/data /opt/caddy/config

# Bring back the database. Logs stay in S3 and are fetched when opened. A
# failed download stops the setup, so an empty database can't replace the backup.
if [ -n "$(aws s3api list-objects-v2 --bucket "$BACKUP_BUCKET" --prefix data/logs.sqlite.bak \
    --query 'Contents[].Key' --output text | grep -v None || true)" ]; then
  aws s3 cp "s3://$BACKUP_BUCKET/data/logs.sqlite.bak" "$DATA_DIR/logs.sqlite" --only-show-errors
fi

# Bring back the HTTPS certificates. Let's Encrypt only gives out 5 a week for
# one address, so a rebuilt server has to reuse them.
CERTS="s3://$BACKUP_BUCKET/caddy/data.tgz"
if [ -n "$(aws s3api list-objects-v2 --bucket "$BACKUP_BUCKET" --prefix caddy/data.tgz \
    --query 'Contents[].Key' --output text | grep -v None || true)" ]; then
  aws s3 cp "$CERTS" - --only-show-errors | tar -xz -C /opt/caddy
fi
chmod 700 /opt/caddy/data

[ -d "$APP_DIR/src" ] || git clone --recursive https://github.com/PX4/flight_review.git "$APP_DIR/src"
cd "$APP_DIR/src"
git checkout "$FR_COMMIT"
git submodule update --init --recursive
python3 "$HERE/add-site-strip.py" app/plot_app/templates/header.html

cat > "$APP_DIR/config_user.ini" <<CONF
[general]
domain_name = ${DOMAIN}
http_protocol = https
log_cache_size = 1
CONF
install -m 755 "$HERE/load-token.sh" /usr/local/bin/flight-review-load-token
/usr/local/bin/flight-review-load-token

# server/upload-gate.py decides who may upload.
{
  # A test copy uses Let's Encrypt's test service, which has no such limit.
  if [ -n "${TEST_CERTS:-}" ]; then
    printf '{\n\tacme_ca https://acme-staging-v02.api.letsencrypt.org/directory\n}\n\n'
  fi
  cat <<CADDY
${DOMAIN} {
	encode zstd gzip
	request_body {
		max_size ${MAX_UPLOAD_MB}MiB
	}
	handle /upload-check {
		reverse_proxy unix//run/gate/gate.sock
	}
	# Flight Review also takes uploads at /, so that address never reaches it.
	redir / /browse
	handle /upload* {
		route {
			# Only the gate may say which repository a log is from.
			request_header -X-Upload-Repo
			forward_auth unix//run/gate/gate.sock {
				uri /check
				header_up X-Upload-Size {http.request.header.Content-Length}
				copy_headers X-Upload-Repo
			}
			request_header -Authorization
			reverse_proxy flight_review_app:5006
		}
	}
	# Deleting takes the password as well as the log's own token.
	handle /edit_entry* {
		forward_auth unix//run/gate/gate.sock {
			uri /check-password
		}
		reverse_proxy flight_review_app:5006
	}
	# Anything else that sends data, whatever the address. (CONNECT is how
	# newer browsers open the websocket that charts use.)
	@writes not method GET HEAD CONNECT
	handle @writes {
		request_body {
			max_size 1MiB
		}
		forward_auth unix//run/gate/gate.sock {
			uri /check
		}
		reverse_proxy flight_review_app:5006
	}
	handle {
		reverse_proxy flight_review_app:5006
	}
}
CADDY
  for d in ${REDIRECT_DOMAINS}; do
    printf '\n%s {\n\tredir https://%s{uri} permanent\n}\n' "$d" "$DOMAIN"
  done
} > /opt/caddy/Caddyfile

docker build -t px4flightreview -f app/Dockerfile app
docker builder prune -af

# Log keeper, upload gate and hourly backup. The keeper and the backup handle
# files the app can write, so they see only those files: a planted link can't
# make them read or delete anything else on the server.
SANDBOX="ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes
TemporaryFileSystem=/opt:ro
BindPaths=$DATA_DIR $APP_DIR/sock
BindReadOnlyPaths=$HERE
InaccessiblePaths=-/etc/shadow -/etc/ssh -/var/lib/amazon -/var/lib/cloud -/var/log"
printf 'BACKUP_BUCKET=%s\n' "$BACKUP_BUCKET" > /etc/flight-review.env
cat > /etc/systemd/system/log-keeper.service <<UNIT
[Unit]
Description=Moves old Flight Review logs to S3 and brings them back on demand

[Service]
EnvironmentFile=/etc/flight-review.env
${SANDBOX}
ExecStart=/usr/bin/python3 $HERE/log-keeper.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/upload-gate.service <<UNIT
[Unit]
Description=Decides who may upload to Flight Review
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/flight-review.env
Environment=SITE_HOST=${DOMAIN} MONTHLY_UPLOAD_GB=${MONTHLY_UPLOAD_GB} MAX_UPLOAD_MB=${MAX_UPLOAD_MB} UPLOAD_REPOS=${UPLOAD_REPOS}
ExecStart=/usr/bin/python3 $HERE/upload-gate.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/flight-review-backup.service <<UNIT
[Unit]
Description=Back up Flight Review logs to S3
After=docker.service

[Service]
Type=oneshot
EnvironmentFile=/etc/flight-review.env
${SANDBOX}
ExecStart=/usr/bin/python3 $HERE/backup.py
UNIT
cat > /etc/systemd/system/flight-review-backup.timer <<UNIT
[Unit]
Description=Hourly Flight Review backup

[Timer]
OnCalendar=hourly
RandomizedDelaySec=300
Persistent=true

[Install]
WantedBy=timers.target
UNIT
cat > /etc/systemd/system/save-certs.service <<UNIT
[Unit]
Description=Save the HTTPS certificates to S3

[Service]
Type=oneshot
EnvironmentFile=/etc/flight-review.env
ExecStart=/bin/bash $HERE/save-certs.sh
UNIT
cat > /etc/systemd/system/save-certs.timer <<UNIT
[Unit]
Description=Save the HTTPS certificates daily

[Timer]
OnActiveSec=10min
OnUnitActiveSec=1d

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now log-keeper.service upload-gate.service

docker network inspect fr >/dev/null 2>&1 || docker network create fr
docker rm -f flight_review_app caddy 2>/dev/null || true

# TMPDIR puts uploads on the same volume as the logs, so finishing an upload
# is a rename instead of a second copy.
docker run -d --name flight_review_app --network fr --restart always \
  --log-opt max-size=20m --log-opt max-file=3 \
  -e PORT=5006 -e USE_PROXY=True -e DOMAIN="${DOMAIN}" \
  -e PYTHONPATH=/opt/overlay -e PYTHONUNBUFFERED=1 -e TMPDIR=/opt/data/tmp \
  -e MAX_UPLOAD_MB="$((MAX_UPLOAD_MB + 1))" \
  -v "${DATA_DIR}:/opt/data" \
  -v "$HERE/overlay:/opt/overlay:ro" \
  -v "$APP_DIR/sock:/run/log-keeper" \
  -v "$APP_DIR/config_user.ini:/opt/service/config_user.ini:ro" \
  px4flightreview

docker run -d --name caddy --network fr --restart always \
  --log-opt max-size=20m --log-opt max-file=3 \
  -p 80:80 -p 443:443 \
  -v /opt/caddy/Caddyfile:/etc/caddy/Caddyfile:ro \
  -v "$APP_DIR/gate:/run/gate" \
  -v /opt/caddy/data:/data -v /opt/caddy/config:/config \
  caddy:2

systemctl enable --now flight-review-backup.timer save-certs.timer
echo "flight-review setup finished"
