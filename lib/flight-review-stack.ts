import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import { Ec2Action, Ec2InstanceAction, SnsAction } from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as route53 from 'aws-cdk-lib/aws-route53';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as assets from 'aws-cdk-lib/aws-s3-assets';
import * as sns from 'aws-cdk-lib/aws-sns';
import { EmailSubscription } from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';

export interface FlightReviewConfig {
  region: string;
  /** Existing Route 53 hosted zone that the site's records go into. */
  hostedZoneId: string;
  zoneName: string;
  /** Record name for the site, relative to the zone (flight-review.derick -> flight-review.derick.mathews.one). */
  hostName: string;
  /** Extra record names that redirect to the site. */
  redirectHostNames: string[];
  /** EC2 instance type. The image architecture follows it (t4g = ARM, t3 = x86). */
  instanceType: string;
  rootVolumeGb: number;
  /** PX4/flight_review commit to build. */
  flightReviewCommit: string;
  /** Largest log that can be uploaded. */
  maxUploadMb: number;
  /** Use Let's Encrypt's test service (browsers don't trust it). For test copies. */
  testCertificates?: boolean;
  /** All uploads together stop at this many GB per calendar month. */
  monthlyUploadGb: number;
  /** GitHub repositories whose workflows may upload without a password: name -> repository id. */
  uploadRepos: Record<string, number>;
  /** Where the storage and traffic alarms go. No address, no emails. */
  alertEmail?: string;
  alertStorageGb: number;
  alertDailyTrafficGb: number;
  /** Sending this many GB in a day turns the server off. */
  stopDailyTrafficGb: number;
}

export interface FlightReviewStackProps extends cdk.StackProps {
  config: FlightReviewConfig;
}

export class FlightReviewStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: FlightReviewStackProps) {
    super(scope, id, props);
    const cfg = props.config;
    const domain = `${cfg.hostName}.${cfg.zoneName}`;
    const redirectDomains = cfg.redirectHostNames.map((h) => `${h}.${cfg.zoneName}`);

    // Holds every log plus an hourly copy of the database. The disk is only a
    // cache in front of it, and a new instance starts from the database copy.
    const backups = new s3.Bucket(this, 'Backups', {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      versioned: true,
      lifecycleRules: [
        {
          noncurrentVersionExpiration: cdk.Duration.days(30),
          abortIncompleteMultipartUploadAfter: cdk.Duration.days(2),
        },
      ],
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    const vpc = ec2.Vpc.fromLookup(this, 'DefaultVpc', { isDefault: true });

    const securityGroup = new ec2.SecurityGroup(this, 'WebSecurityGroup', {
      vpc,
      description: 'Flight Review: HTTP and HTTPS only (shell access is via SSM)',
    });
    securityGroup.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(80), 'HTTP (redirect and certificate issuance)');
    securityGroup.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), 'HTTPS');

    const role = new iam.Role(this, 'InstanceRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore')],
    });
    // Enough to back up, restore and delete logs, but not to erase the old
    // versions the bucket keeps, so a break-in can't destroy the backups.
    role.addToPolicy(new iam.PolicyStatement({ actions: ['s3:ListBucket'], resources: [backups.bucketArn] }));
    role.addToPolicy(
      new iam.PolicyStatement({
        actions: ['s3:GetObject', 's3:PutObject', 's3:DeleteObject', 's3:AbortMultipartUpload'],
        resources: [backups.arnForObjects('*')],
      }),
    );
    // The managed policy above can read every parameter in the account.
    role.addToPolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        actions: ['ssm:GetParameter', 'ssm:GetParameters'],
        notResources: [`arn:aws:ssm:*:${this.account}:parameter/flight-review/*`],
      }),
    );

    const instanceType = new ec2.InstanceType(cfg.instanceType);
    const machineImage = ec2.MachineImage.latestAmazonLinux2023({
      cpuType:
        instanceType.architecture === ec2.InstanceArchitecture.ARM_64
          ? ec2.AmazonLinuxCpuType.ARM_64
          : ec2.AmazonLinuxCpuType.X86_64,
      // Pin the image in cdk.context.json; otherwise every new Amazon Linux
      // release would replace the instance on the next deploy.
      cachedInContext: true,
    });

    // The setup files. A change to any of them changes the user data, which
    // replaces the instance.
    const server = new assets.Asset(this, 'ServerFiles', {
      path: path.join(__dirname, '..', 'server'),
      exclude: ['__pycache__', '*.pyc'],
    });
    server.grantRead(role);
    const uploadRepos = Object.entries(cfg.uploadRepos).map(([name, id]) => {
      if (!/^[\w.-]+\/[\w.-]+$/.test(name) || !Number.isInteger(id)) throw new Error(`uploadRepos: bad entry ${name}`);
      return `${name}=${id}`;
    });
    const userData = ec2.UserData.custom(
      [
        '#!/bin/bash',
        'set -euo pipefail',
        'exec > >(tee -a /var/log/flight-review-setup.log) 2>&1',
        'mkdir -p /opt/flight_review/server',
        `aws s3 cp ${server.s3ObjectUrl} /tmp/server.zip --only-show-errors`,
        'python3 -m zipfile -e /tmp/server.zip /opt/flight_review/server',
        `export DOMAIN="${domain}" REDIRECT_DOMAINS="${redirectDomains.join(' ')}"`,
        `export FR_COMMIT="${cfg.flightReviewCommit}" BACKUP_BUCKET="${backups.bucketName}"`,
        `export MAX_UPLOAD_MB="${cfg.maxUploadMb}" MONTHLY_UPLOAD_GB="${cfg.monthlyUploadGb}"`,
        `export UPLOAD_REPOS="${uploadRepos.join(',')}"`,
        ...(cfg.testCertificates ? ['export TEST_CERTS=1'] : []),
        'bash /opt/flight_review/server/setup.sh',
      ].join('\n'),
    );

    const instance = new ec2.Instance(this, 'Instance', {
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC, availabilityZones: [`${cfg.region}a`] },
      instanceType,
      machineImage,
      securityGroup,
      role,
      userData,
      // The setup script only runs on first boot, so a changed script means a new instance.
      userDataCausesReplacement: true,
      httpTokens: ec2.HttpTokens.REQUIRED,
      httpPutResponseHopLimit: 1, // the app's container can't get the server's AWS credentials
      blockDevices: [
        {
          deviceName: '/dev/xvda',
          volume: ec2.BlockDeviceVolume.ebs(cfg.rootVolumeGb, {
            volumeType: ec2.EbsDeviceVolumeType.GP3,
            encrypted: true,
          }),
        },
      ],
    });
    cdk.Tags.of(instance).add('Name', cfg.hostName);

    // Email alarms, and a traffic limit that turns the site off.
    const day = cdk.Duration.days(1);
    const page = `https://${cfg.region}.console.aws.amazon.com/ec2/home?region=${cfg.region}#InstanceDetails:instanceId=${instance.instanceId}`;
    const onMac = (state: string) => `On your Mac, run: ${path.resolve(__dirname, '..', 'scripts', 'switch.sh')} ${state}`;
    const alarm = (id: string, metric: cloudwatch.IMetric, gb: number, alarmDescription: string) =>
      new cloudwatch.Alarm(this, id, {
        metric,
        threshold: gb * 1e9,
        evaluationPeriods: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.IGNORE,
        alarmDescription,
      });
    const network = (metricName: string) =>
      new cloudwatch.Metric({
        namespace: 'AWS/EC2',
        metricName,
        dimensionsMap: { InstanceId: instance.instanceId },
        statistic: 'Sum',
        period: day,
      });
    // Only what is sent out: that is what AWS charges for, and an alarm that
    // stops a server has to watch a single metric.
    const stop = alarm(
      'TrafficStop',
      network('NetworkOut'),
      cfg.stopDailyTrafficGb,
      `Flight Review sent ${cfg.stopDailyTrafficGb} GB or more in a day, so it was turned off. Nothing was deleted. TO TURN IT BACK ON: ${onMac('on')} -- Or open this, sign in, and choose Instance state > Start instance: ${page}`,
    );
    stop.addAlarmAction(new Ec2Action(Ec2InstanceAction.STOP));
    new cdk.CfnOutput(this, 'TrafficStopAlarm', { value: stop.alarmName });

    if (cfg.alertEmail) {
      const topic = new sns.Topic(this, 'Alerts', { displayName: 'Flight Review' });
      topic.addSubscription(new EmailSubscription(cfg.alertEmail));
      const email = new SnsAction(topic);
      stop.addAlarmAction(email);
      const howToStop = `TO TURN THE SITE OFF: ${onMac('off')} -- Or open this, sign in, and choose Instance state > Stop instance (not Terminate): ${page}`;
      alarm(
        'StorageAlarm',
        // Measured by S3 once a day; includes old versions.
        new cloudwatch.Metric({
          namespace: 'AWS/S3',
          metricName: 'BucketSizeBytes',
          dimensionsMap: { BucketName: backups.bucketName, StorageType: 'StandardStorage' },
          statistic: 'Maximum',
          period: day,
        }),
        cfg.alertStorageGb,
        `Flight Review is storing ${cfg.alertStorageGb} GB or more of logs. ${howToStop}`,
      ).addAlarmAction(email);
      alarm(
        'TrafficAlarm',
        new cloudwatch.MathExpression({
          expression: 'in + out',
          usingMetrics: { in: network('NetworkIn'), out: network('NetworkOut') },
          period: day,
          label: 'Traffic',
        }),
        cfg.alertDailyTrafficGb,
        `Flight Review moved ${cfg.alertDailyTrafficGb} GB or more in a day. ${howToStop}`,
      ).addAlarmAction(email);
    }

    const eip = new ec2.CfnEIP(this, 'Address', { domain: 'vpc' });
    new ec2.CfnEIPAssociation(this, 'AddressAssociation', {
      allocationId: eip.attrAllocationId,
      instanceId: instance.instanceId,
    });

    const zone = route53.HostedZone.fromHostedZoneAttributes(this, 'Zone', {
      hostedZoneId: cfg.hostedZoneId,
      zoneName: cfg.zoneName,
    });
    for (const name of [cfg.hostName, ...cfg.redirectHostNames]) {
      new route53.ARecord(this, `Record-${name}`, {
        zone,
        recordName: name,
        target: route53.RecordTarget.fromIpAddresses(eip.attrPublicIp),
        ttl: cdk.Duration.minutes(5),
      });
    }

    new cdk.CfnOutput(this, 'Url', { value: `https://${domain}` });
    new cdk.CfnOutput(this, 'InstanceId', { value: instance.instanceId });
    new cdk.CfnOutput(this, 'PublicIp', { value: eip.attrPublicIp });
    new cdk.CfnOutput(this, 'BackupBucket', { value: backups.bucketName });
  }
}
