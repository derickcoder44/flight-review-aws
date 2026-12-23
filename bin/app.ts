#!/usr/bin/env node
import { execFileSync } from 'child_process';
import * as cdk from 'aws-cdk-lib';
import { FlightReviewStack, FlightReviewConfig } from '../lib/flight-review-stack';

const app = new cdk.App();
const settings = app.node.tryGetContext('flightReview');
// Personal settings live encrypted in Parameter Store, not in the repo (see README).
const secret = (name: string) =>
  execFileSync(
    'aws',
    ['ssm', 'get-parameter', '--region', settings.region, '--name', `/flight-review/${name}`, '--with-decryption',
      '--query', 'Parameter.Value', '--output', 'text'],
    { encoding: 'utf8' },
  ).trim();
const config = { ...settings, hostedZoneId: secret('hosted-zone-id'), alertEmail: secret('alert-email') } as FlightReviewConfig;
const env = { account: process.env.CDK_DEFAULT_ACCOUNT, region: config.region };

new FlightReviewStack(app, 'FlightReview', {
  env,
  description: 'PX4 Flight Review on a single EC2 instance behind Caddy',
  config,
});

// A throwaway copy for trying a change or a newer Flight Review:
// scripts/try-update.sh deploys it, tests it and removes it again.
const testCommit = app.node.tryGetContext('testCommit') as string | undefined;
if (testCommit) {
  new FlightReviewStack(app, 'FlightReviewTest', {
    env,
    description: 'Temporary copy of FlightReview for testing',
    config: {
      ...config,
      hostName: `test-${config.hostName}`,
      redirectHostNames: [],
      alertEmail: undefined,
      testCertificates: true,
      flightReviewCommit: testCommit,
    },
  });
}
