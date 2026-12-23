# flight-review-aws

CDK app that hosts [PX4 Flight Review](https://github.com/PX4/flight_review)
at `https://flight-review.derick.mathews.one` on one small EC2 instance.

## What it creates (stack `FlightReview`, us-west-2)

- One EC2 instance (Amazon Linux 2023) running Flight Review and Caddy in
  Docker. Caddy gets HTTPS certificates automatically.
- An Elastic IP and DNS records in the existing `mathews.one` zone.
- A security group that allows only ports 80 and 443. Shell access is through
  SSM Session Manager; there is no SSH key.
- An S3 bucket holding the logs and an hourly copy of the database. It is kept
  if the stack is deleted, and deleted objects can be recovered for 30 days.

## How logs are stored

The disk is a first-in, first-out cache. When less than 1.5 GB is free, the
logs that arrived longest ago move to S3. Opening one brings it back, which
takes a few seconds. `server/log-keeper.py` does this; its activity is in
`journalctl -u log-keeper`. New logs are copied to S3 hourly, so replacing the
instance loses at most the last hour of uploads.

## Updating Flight Review

Flight Review's own code is not modified. Everything added here lives in
`server/` and attaches when it starts (`server/overlay/sitecustomize.py`), so
an update is just a newer commit:

```bash
npm run try-update      # latest main; add -- <commit> for a specific one
npm run deploy          # only if the checks passed
```

The first command builds a separate copy, runs `scripts/smoke-test.sh` against
it, removes it, and records the new commit in `cdk.json`. The one cosmetic
edit, the strip at the top of the page, is skipped if the header ever changes.

## Uploading

Viewing is open to everyone. The upload page first shows a Cloudflare Turnstile
"I'm not a bot" check, which lasts 12 hours. Scripts such as the CI pipeline
can't pass that, so they log in instead: user `flight`, password in Parameter
Store. To copy it:

```bash
aws ssm get-parameter --region us-west-2 --name /flight-review/upload-password \
  --with-decryption --query Parameter.Value --output text | pbcopy
```

GitHub workflows don't need the password. Each run can get a short-lived ID that
GitHub signs, and the server accepts it for uploads if the repository is in
`uploadRepos` in `cdk.json` (name and id; `gh api repos/OWNER/NAME --jq .id`).
The log's description then starts with the repository's name. Adding or removing
a repository takes effect on the next deploy.

To set the Turnstile keys, create a widget for `flight-review.derick.mathews.one`
in the Cloudflare dashboard, copy its secret key, and run
`scripts/set-turnstile-keys.sh <site key>`. Until keys are set, the upload page
asks for the password. The same check covers every request that sends data, and
deleting a log takes the password. `server/upload-gate.py` implements all of this. The
size limit is `maxUploadMb` in `cdk.json`. All uploads together stop at
`monthlyUploadGb` per calendar month (UTC); deleted logs don't count.

## Email alarms

The address in Parameter Store (`/flight-review/alert-email`) gets a mail when S3 holds `alertStorageGb` or more (S3 measures once
a day, old versions included), or when the server moves `alertDailyTrafficGb` or
more in and out in a day. At `stopDailyTrafficGb` sent out in a day, the server is
also turned off; turn it back on with the kill switch below. AWS first sends a mail with a link to confirm the
address; nothing arrives until that is clicked.

## Kill switch

`scripts/switch.sh off` stops the server and `scripts/switch.sh on` starts it
again; nothing is deleted. The alarm mails link to the server's page in the AWS
console, where Instance state > Stop instance does the same. While it is off, the
disk, address and S3 storage still cost a few dollars a month.

## 3D view (Cesium token)

Create a token at https://ion.cesium.com/tokens with only the `assets:read`
scope and, under allowed URLs, `https://flight-review.derick.mathews.one`.
Copy it, then run `scripts/set-cesium-token.sh`. The token is stored encrypted
in Parameter Store, but the 3D page sends it to every visitor's browser, which
is why the URL restriction matters.

## Settings that are not in this repo

Two personal settings are read from Parameter Store when deploying. To set them:

```bash
aws ssm put-parameter --region us-west-2 --type SecureString --overwrite \
  --name /flight-review/alert-email --value you@example.com
aws ssm put-parameter --region us-west-2 --type SecureString --overwrite \
  --name /flight-review/hosted-zone-id --value <Route 53 zone id>
```

## Bootstrap

This app uses its own CDK bootstrap (qualifier `fltreview`), because the default
one in this account is restricted to the personal site. Already done for
us-west-2; in a new region run:

```bash
npx cdk bootstrap --qualifier fltreview --toolkit-stack-name CDKToolkit-flight-review
```

## Commands

```bash
npm install
npm test            # unit tests: server scripts and the AWS setup
npm run diff        # preview
npm run deploy      # unit tests, deploy, then the integration test on the live site
npm run integ       # just the integration test, on the live site
aws ssm start-session --region us-west-2 --target <InstanceId output>
```

A change that replaces the instance means about 5 minutes of downtime. The
integration test uploads a log, checks it end to end and deletes it.

Setup log on the instance: `/var/log/flight-review-setup.log`.
