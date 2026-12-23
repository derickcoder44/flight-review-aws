import { test } from 'node:test';
import * as assert from 'node:assert';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { FlightReviewStack } from '../lib/flight-review-stack';

const config = {
  region: 'us-west-2',
  hostedZoneId: 'ZONE',
  zoneName: 'example.com',
  hostName: 'logs.me',
  redirectHostNames: ['old'],
  instanceType: 't4g.micro',
  rootVolumeGb: 10,
  flightReviewCommit: 'abc123',
  maxUploadMb: 1024,
  monthlyUploadGb: 40,
  uploadRepos: { 'me/pipeline': 42 },
  alertEmail: 'me@example.com',
  alertStorageGb: 1000,
  alertDailyTrafficGb: 100,
  stopDailyTrafficGb: 200,
};
const synth = (changes = {}) =>
  Template.fromStack(
    new FlightReviewStack(new cdk.App(), 'Test', {
      env: { account: '111111111111', region: 'us-west-2' },
      config: { ...config, ...changes },
    }),
  );
const template = synth();

test('only web ports are open', () => {
  const groups = Object.values(template.findResources('AWS::EC2::SecurityGroup'));
  const ports = groups.flatMap((g) => g.Properties.SecurityGroupIngress.map((r: any) => [r.FromPort, r.ToPort]));
  assert.deepStrictEqual(ports, [[80, 80], [443, 443]]);
});

test('logs survive deleting the stack, and deletions can be undone', () => {
  template.hasResource('AWS::S3::Bucket', {
    DeletionPolicy: 'Retain',
    UpdateReplacePolicy: 'Retain',
    Properties: {
      VersioningConfiguration: { Status: 'Enabled' },
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, RestrictPublicBuckets: true,
      },
    },
  });
});

test('disk is encrypted and the configured size', () => {
  template.hasResourceProperties('AWS::EC2::Instance', {
    InstanceType: 't4g.micro',
    BlockDeviceMappings: [{ Ebs: { Encrypted: true, VolumeSize: 10, VolumeType: 'gp3' } }],
  });
});

test('instance metadata requires tokens and is out of reach of containers', () => {
  template.hasResourceProperties('AWS::EC2::Instance', {
    MetadataOptions: { HttpTokens: 'required', HttpPutResponseHopLimit: 1 },
  });
});

test('the site and its redirects point at the server', () => {
  for (const name of ['logs.me.example.com.', 'old.example.com.']) {
    template.hasResourceProperties('AWS::Route53::RecordSet', { Name: name, Type: 'A' });
  }
});

test('first boot gets the version and upload limit', () => {
  const instance = Object.values(template.findResources('AWS::EC2::Instance'))[0];
  const script = JSON.stringify(instance.Properties.UserData);
  assert.match(script, /FR_COMMIT=\\+"abc123/);
  assert.match(script, /MAX_UPLOAD_MB=\\+"1024/);
  assert.match(script, /UPLOAD_REPOS=\\+"me\/pipeline=42/);
  assert.throws(() => synth({ uploadRepos: { 'a/b"; rm -rf /': 1 } }), /bad entry/);
});

test('a new Flight Review version replaces the server', () => {
  const id = (t: Template) => Object.keys(t.findResources('AWS::EC2::Instance'))[0];
  assert.notStrictEqual(id(synth({ flightReviewCommit: 'def456' })), id(template));
  assert.strictEqual(id(synth()), id(template));
});

test('S3 access is limited to named buckets', () => {
  const policies = Object.values(template.findResources('AWS::IAM::Policy'));
  for (const s of policies.flatMap((p) => p.Properties.PolicyDocument.Statement)) {
    if (s.Effect === 'Deny') continue;
    assert.notStrictEqual(s.Resource, '*');
    for (const a of [s.Action].flat()) assert.match(a, /^s3:/);
  }
});

test('the server cannot erase old versions of backups, or read other secrets', () => {
  const statements = Object.values(template.findResources('AWS::IAM::Policy')).flatMap((p) => p.Properties.PolicyDocument.Statement);
  for (const a of statements.filter((s) => s.Effect === 'Allow').flatMap((s) => [s.Action].flat())) {
    assert.doesNotMatch(a, /^s3:(\*|Delete\*|DeleteObject(\*|Version)|PutBucket|PutLifecycle)/);
  }
  const deny = statements.find((s) => s.Effect === 'Deny');
  assert.match(JSON.stringify(deny.NotResource), /parameter\/flight-review\/\*/);
});

test('emails at 1 TB stored and 100 GB of traffic, and turns off at 200 GB sent', () => {
  template.hasResourceProperties('AWS::SNS::Subscription', { Protocol: 'email', Endpoint: 'me@example.com' });
  const alarms = (t: Template) => Object.values(t.findResources('AWS::CloudWatch::Alarm')).map((a) => a.Properties);
  const stops = (a: any) => JSON.stringify(a.AlarmActions).includes(':ec2:stop');
  const byThreshold = Object.fromEntries(alarms(template).map((a) => [a.Threshold / 1e9, a]));
  assert.deepStrictEqual(Object.keys(byThreshold), ['100', '200', '1000']);
  for (const [gb, a] of Object.entries(byThreshold)) {
    assert.strictEqual(stops(a), gb === '200');
    assert.strictEqual(a.AlarmActions.length, gb === '200' ? 2 : 1); // every one sends an email
    assert.match(JSON.stringify(a.AlarmDescription), /#InstanceDetails:instanceId=/);
    assert.match(JSON.stringify(a.AlarmDescription), gb === '200' ? /scripts\/switch\.sh on / : /scripts\/switch\.sh off /);
  }
  const quiet = alarms(synth({ alertEmail: undefined }));
  assert.ok(quiet.length === 1 && stops(quiet[0]) && quiet[0].AlarmActions.length === 1);
});
