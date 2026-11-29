# Resilience, backups and incident response

Contents: single points of failure behind an ALB, Aurora replicas and failover, AWS Backup plans and selections, from schedule to RPO, immutable and isolated copies, checking it with `resilience_audit.py`, a cyber vault pipeline, the vault workflow in Step Functions, incident response order, investigating with Athena over CloudTrail, preserving evidence, eradicating access, hardening after an incident, doc sources. ALB health checks for containers are in `serverless-apps.md`, VPC endpoints and `aws:SourceVpce` policies in `network-and-iam.md`, and regulatory context in `security-and-compliance.md` and `financial-services.md`. Rules marked "observed in testing" were seen in practice but aren't stated in the AWS docs.

## Single points of failure behind an ALB

- Replace a lone instance with an EC2 Auto Scaling group whose subnets cover two or more AZs. The subnets decide the AZs; balanced placement then spreads instances across them.
- Turn on ELB health checks for the group. By default Auto Scaling ignores the load balancer's health checks, so an instance whose app is down while the VM is fine is never replaced. Set the health check grace period on purpose: the console defaults to 300 seconds, the CLI and SDKs to 0.
- Auto Scaling creates `AWSServiceRoleForAutoScaling` the first time you create a group. Right after that, a group was created without its scaling policy, with a banner saying the role wasn't available yet; adding the policy again a few minutes later worked (observed in testing). Creating the role beforehand avoids the race.
- Min = max = desired keeps the instance count, but target tracking can then never add an instance. Use min 2 for availability and a higher max.
- Instances in the group are rebuilt from the launch template, so the template (and its AMI) is the recovery path, not instance backups. Bake the app into the AMI rather than downloading and `pip install`ing it at every boot, which is slow and lets instances differ.
- Before terminating an old standalone instance, check that the group's instances are running and passing checks, then reload the ALB page to see which instance answers.
- Don't put database passwords in launch template user data. Every template version keeps them, and anyone with `ec2:DescribeLaunchTemplateVersions` can read them. Read the secret at boot from Secrets Manager, and rotate one that was exposed.

## Aurora replicas and failover

- For Aurora, Multi-AZ means at least one replica in a different AZ from the writer. With a writer alone, a failure means waiting for a replacement instance rather than failing over.
- Failover promotes the replica with the highest priority, which is the lowest promotion tier (0 is first); among equals, the largest instance. Put the replica you want promoted in another AZ at tier 0, with the writer's instance class so it can take the write load.
- Apps write through the cluster endpoint, which follows the writer after a failover, and can send reads to the reader endpoint. An app configured with only the writer's endpoint uses the replica purely as a failover target.
- An RDS Multi-AZ DB cluster (one writer and two readable standbys in three AZs) is a different, non-Aurora product; don't mix up the two when a requirement says "Multi-AZ".

## AWS Backup plans and selections

- A plan has rules (schedule, start and completion windows, retention, copy actions) and selections (which resources, and the IAM role that backs them up). Add a new selection rather than rebuilding an existing one to cover one more resource.
- AWS Backup protects an S3 bucket only with versioning enabled. Turn it on first, and add a lifecycle rule that expires noncurrent versions, or storage keeps growing.
- The backup role must trust `backup.amazonaws.com`. Attach `AWSBackupServiceRolePolicyForBackup` and `AWSBackupServiceRolePolicyForRestores`, plus `AWSBackupServiceRolePolicyForS3Backup` and `AWSBackupServiceRolePolicyForS3Restore` for buckets.
- A selection takes resources (`Resources` or `ListOfTags`), removes `NotResources`, and keeps only what also matches `Conditions`.
- Name resources by ARN. A selection of all EC2 instances also backs up Auto Scaling instances, which are disposable.
- Check the plan against the runbook or design that describes it. A table the design says is backed up but that no selection includes is not backed up; `resilience_audit.py --require ARN` catches it.
- Test restores. Restore testing plans run restores on a schedule, and Backup Audit Manager reports on whether plans meet controls you choose.

```json
{"BackupPlanName": "app-backup-plan",
 "Rules": [{"RuleName": "every-6h", "TargetBackupVaultName": "app-vault",
            "ScheduleExpression": "cron(0 0/6 ? * * *)", "ScheduleExpressionTimezone": "UTC",
            "StartWindowMinutes": 60, "CompletionWindowMinutes": 720,
            "Lifecycle": {"DeleteAfterDays": 35},
            "CopyActions": [{"DestinationBackupVaultArn": "arn:aws:backup:us-west-2:111122223333:backup-vault:dr-vault",
                             "Lifecycle": {"DeleteAfterDays": 35}}]}]}
```

## From schedule to RPO

- A job may start anywhere in its rule's start window (the console default is "start within 8 hours", "complete within 7 days"; `StartWindowMinutes` must be at least 60), and a recovery point is dated by when its job started. So the worst time between recovery points is the worst gap between scheduled starts plus the start window.
- Through the API, schedules are in UTC unless you set `ScheduleExpressionTimezone`; the console's default start time is 00:30 in your system's time zone. An "every 12 hours" rule in Australia/Sydney time has one 13-hour gap on the day daylight saving ends; with the default window, recovery points can be 21 hours apart against a 12-hour objective.
- Set `ScheduleExpressionTimezone` on purpose. AWS Backup warns that daylight saving time can affect plans and points to EventBridge Scheduler's rules: a local time that doesn't exist on the spring-forward day is skipped, so a daily 02:00 New York rule leaves a 47-hour gap, and an ambiguous fall-back time runs once, at its second occurrence. UTC has neither.
- AWS Backup evaluates cron expressions from 00:00 to 23:59, so an "every 12 hours" rule whose start time is after 11:59 runs once a day.
- When the start windows of two rules overlap, AWS Backup keeps the backup of the rule with the longer retention, counting the whole start window. An hourly rule next to a 12-hourly rule with an 8-hour window and longer retention loses the hourly jobs inside that window, which can leave about 9 hours between recovery points.
- For a true 12-hour RPO, shorten the start window and schedule more often (every 6 hours with a 1-hour window), or turn on continuous backups for the resources that support them. Continuous backups cover S3, RDS and Aurora (and SAP HANA on EC2), keep 1 to 35 days, and don't support RDS Multi-AZ DB clusters.
- "Every 12 hours" in the console became `cron(30 0/12 ? * * *)`.

## Immutable and isolated copies

- A vault with the AWS managed key and no Vault Lock lets anyone with the right permissions delete recovery points. Use a customer managed KMS key, Vault Lock, and a copy to a vault in another Region and another account.
- Vault Lock in governance mode can be removed by users with the right IAM permissions. Compliance mode (`--changeable-for-days`, 3 to 36,500 days) can be removed only during its grace period; after that, nobody, the root user and AWS included, can remove the lock or delete recovery points before their retention ends.
- A logically air-gapped vault holds recovery points in a vault that AWS Backup isolates from your account, for sharing and restore from another account.
- Vault Lock has been assessed by Cohasset Associates for environments subject to SEC 17a-4, CFTC and FINRA rules; the assessment is linked from the Vault Lock page.
- Recovery points in a locked vault can't be deleted before their lifecycle ends, so a retention of "Always" in a compliance-mode vault keeps them, and their storage charges, for good.

```bash
aws backup put-backup-vault-lock-configuration --backup-vault-name app-vault \
  --min-retention-days 35 --max-retention-days 3650 --changeable-for-days 3
```

## Checking it with `resilience_audit.py`

`scripts/resilience_audit.py` reads a snapshot in boto3 shapes (or collects one read-only with `--live`) and reports single points of failure and backup gaps. It simulates every scheduled run of each rule in its time zone, adds the start window, merges overlapping rules, and fails closed when a schedule can't be evaluated. On the bundled snapshot it reports the 21-hour RPO and the uncovered table as errors, and EC2-only health checks, no copy, no Vault Lock and the EC2 wildcard as warnings.

```bash
python scripts/resilience_audit.py scripts/fixtures/resilience_audit/workload_snapshot.json --rpo-hours 12 \
  --min-retention-days 35 --require arn:aws:dynamodb:us-east-1:111122223333:table/app-table
python scripts/resilience_audit.py --live --region us-east-1 --asg app-asg --plan-id PLAN_ID --rpo-hours 12 --save snap.json
```

Exit 1 means non-compliant and 2 means the tool couldn't run, so CI can tell them apart. On Windows, `pip install tzdata` first, or every non-UTC rule is unparsed and `--rpo-hours` fails.

## A cyber vault pipeline

The pattern: a backup server uploads to an ingress bucket, an EventBridge rule starts a workflow per object, the workflow copies the file to an analytics bucket, checks it, and copies clean files to a vault bucket. Suspect files stay in analytics for forensics.

- Give each bucket one job: ingress is emptied by the workflow, analytics is quarantine, and the vault holds only clean copies.
- The vault needs S3 Object Lock in compliance mode with a default retention. Object Lock works only on versioned buckets; you can turn it on for an existing bucket, and once on it stays on. Without it, the "vault" is a bucket anyone with `s3:DeleteObject` can empty.
- In governance mode, a user with `s3:BypassGovernanceRetention` can delete locked versions. For ransomware, use compliance mode, and test the retention period on a test bucket first.
- Put the vault in a separate account with a customer managed key whose key policy the production account can't change. One account and the `aws/s3` key for all three buckets means a compromised production admin reaches the vault.
- Turn on EventBridge notifications for the ingress bucket and filter `Object Created` events by bucket name in a rule. Each object starts its own execution.
- Macie checks for sensitive data, not malware. Add GuardDuty Malware Protection for S3 on the ingress bucket and turn on its object tagging: a Choice rule can read the `GuardDutyMalwareScanStatus` tag (`NO_THREATS_FOUND`, `THREATS_FOUND`, `UNSUPPORTED`, `ACCESS_DENIED`, `FAILED`). Treat anything but `NO_THREATS_FOUND` as not clean.
- A Macie one-time classification job took about 11 minutes even for a file under 1 KB (observed in testing). Macie jobs don't suit per-object, low-latency checks; for volume, use automated sensitive data discovery or batch files per job.
- Without a discovery results repository, Macie keeps detailed results for 90 days. Configure one (an S3 bucket and a KMS key) for audit evidence.
- "pandas can parse it" catches broken encoding but not an encrypted file that still looks like text, or truncation. Compare a checksum from the backup source (`ChecksumSHA256` on upload) instead.

```json
{"source": ["aws.s3"], "detail-type": ["Object Created"],
 "detail": {"bucket": {"name": ["example-ingress-bucket"]}}}
```

## The vault workflow in Step Functions

- Order inside a state: InputPath, Parameters, the task, ResultSelector, ResultPath, OutputPath.
- Workflow Studio's Lambda state starts with `OutputPath: "$.Payload"`, which drops the input. Clear it and set `ResultPath: "$.detail.TaskResult"` so later states still see the bucket and key.
- A Parallel state's output is an array with one element per branch.
- With no matching rule and no `Default`, a Choice fails with `States.NoChoiceMatched`. With a Default, check which values fall through to it: two of four statuses sharing a Default branch is easy to miss.
- `arn:aws:states:::aws-sdk:s3:deleteObject` calls S3 without a Lambda; parameters use the API's names (`Bucket`, `Key`).
- A Lambda that polls Macie with `time.sleep(60)` runs and bills for the whole job. Use a Wait, describe, Choice loop in the workflow instead: Standard workflows are priced by state transition, so a Wait costs the same whether it lasts a second or an hour.
- A copy function that catches and prints its exception lets a failed vault copy still report "vaulted", and the next branch deletes the only clean copy from analytics. Raise on failure, and check the vault copy's checksum before any delete.
- `sys.exit()` inside a Lambda turns an AWS error into a confusing `SystemExit`; raise instead and let Retry and Catch handle it.
- Scope deletes to the ingress and analytics prefixes, and allow `PutObject` on the vault only from the copy role.

## Incident response order

A typical chain: SSRF against IMDSv1 leaks an instance role's credentials, then the attacker adds IAM users and a command-and-control SSM document, launches mining instances and copies data to their own buckets.

1. Investigate before you delete. Evidence you delete can't prove anything later.
2. Preserve: a forensic AMI of each compromised instance, copies of the stolen objects in a forensic bucket, and the malicious document's content.
3. Eradicate: terminate, delete users and documents, delete the staging buckets, block the attacker IPs.
4. Harden: IMDSv2, security groups, least-privilege roles, a private database, public access blocks, logging and Config rules.

## Investigating with Athena over CloudTrail

- When CloudTrail event history isn't available, query the trail's S3 logs with Athena.
- A table defined over the raw log files, with one row per file and a `records` array, failed with `COLUMN_NOT_FOUND` on `eventsource` until the array was unnested (observed in testing). The table in Athena's CloudTrail docs has one row per event; UNNEST its nested arrays, such as `resources`, the same way.
- Sort source IPs: `*.amazonaws.com`, `AWS Internal` and private ranges are AWS services or internal; addresses in AWS EC2 ranges are often your own automation. Attackers show up as public IPs outside AWS acting as the compromised principal.
- Your own console IP appears once you start remediating (DeleteBucket, PutPublicAccessBlock). Exclude it before you choose which IPs to block.

```sql
SELECT r.sourceipaddress ip, count(*) c, array_join(array_agg(DISTINCT r.eventname), ',') events
FROM cloudtrail_logs.cloudtrail_events CROSS JOIN UNNEST(records) AS t(r)
WHERE r.eventsource = 's3.amazonaws.com' AND r.sourceipaddress NOT LIKE '%amazonaws.com'
GROUP BY 1 ORDER BY 2 DESC;

SELECT r.eventtime, r.eventname, r.sourceipaddress,
       coalesce(r.useridentity.username, split_part(r.useridentity.arn, '/', 2)) who
FROM cloudtrail_logs.cloudtrail_events CROSS JOIN UNNEST(records) AS t(r)
WHERE r.eventname IN ('CreateUser', 'CreateAccessKey', 'AttachUserPolicy', 'CreateDocument', 'RunInstances', 'CreateBucket')
ORDER BY r.eventtime;
```

## Preserving evidence

- Mining instances hide with names copied from real hosts. Look for instances in a different VPC, with public IPs and no role, outside the Auto Scaling group.
- Create the forensic AMI, tag the image and its snapshots with the incident type and the source instance ID, and wait for Available before you terminate. Skipping the reboot is faster, and a crash-consistent snapshot is usually enough.
- Copy the attacker's objects to the forensic bucket before deleting them.
- Save the content of each malicious SSM document before deleting it.

## Eradicating access

- The S3 console's Empty bucket failed with AccessDenied on `s3:DeleteObjectVersion` for a role without that permission (observed in testing). Selecting the objects and deleting them, then deleting the bucket, worked with `s3:DeleteObject` on an unversioned bucket.
- The IAM console requires you to deactivate a user's active access keys before deleting the user. Deleting then removes the password, group memberships, inline policies and MFA device, and detaches managed policies.
- Delete malicious documents from Systems Manager, Documents, Owned by me.
- Block attacker IPs with network ACL deny rules numbered below the allow rule, because rules are evaluated in number order and the first match wins. NACLs are stateless and apply to the whole subnet.
- Attach the least-privilege policy to the instance role before removing the broad ones, and check that it keeps what the app needs (Secrets Manager reads, Session Manager).

```bash
aws ec2 create-network-acl-entry --network-acl-id acl-0abc --ingress --rule-number 10 \
  --protocol -1 --rule-action deny --cidr-block 198.51.100.7/32
```

## Hardening after an incident

- Require IMDSv2 with a hop limit of 1 in a new launch template version, point the Auto Scaling group at that version, and start an instance refresh: running instances keep their old settings until they're replaced.
- Chain security groups: ALB from the internet on 80 and 443, web tier only from the ALB's group, database only from the web tier's group. Remove 22 from anywhere and use Session Manager instead.
- Before making the database not publicly accessible, make sure its security group allows the app tier, or the app loses the database. Also set backup retention of 7 days or more and deletion protection, and apply immediately. Apply immediately also applies any pending modifications and can cause downtime, and turning backups on from a retention of 0 causes an outage. The change took 5 to 10 minutes (observed in testing).
- Turn on S3 Block Public Access on the bucket and for the account, and delete bucket policies that grant `"Principal": {"AWS": "*"}`.
- Turn on CloudTrail log file validation, confirm the trail is logging, and give the trail bucket a lifecycle rule.
- Set up the AWS Config recorder for all resource types, and check the console's resource-type overrides: an IAM exclusion there meant IAM resources weren't recorded (observed in testing). Useful managed rules: `s3-bucket-public-read-prohibited`, `s3-bucket-public-write-prohibited`, `rds-instance-public-access-check`, `restricted-ssh`, `vpc-flow-logs-enabled`, `cloudtrail-enabled`. Rule names and identifiers differ in the API and CloudFormation: for example `restricted-ssh` is `INCOMING_SSH_DISABLED` and `cloudtrail-enabled` is `CLOUD_TRAIL_ENABLED`.

```bash
aws ec2 create-launch-template-version --launch-template-id lt-0abc --source-version 1 \
  --launch-template-data '{"MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 1, "HttpEndpoint": "enabled"}}'
aws autoscaling update-auto-scaling-group --auto-scaling-group-name app-asg --launch-template LaunchTemplateId=lt-0abc,Version=2
aws autoscaling start-instance-refresh --auto-scaling-group-name app-asg
```

## Doc sources

- AWS Backup: aws-backup/latest/devguide/s3-backups.html, creating-a-backup-plan.html, plan-options-and-configuration.html, assigning-resources-json.html, point-in-time-recovery.html, vault-lock.html, logicallyairgappedvault.html, aws-backup/latest/APIReference/API_BackupRuleInput.html, API_PutBackupVaultLockConfiguration.html, restore-testing.html, aws-backup-audit-manager.html, iam-service-roles.html, security-iam-awsmanpol.html
- EventBridge Scheduler: scheduler/latest/UserGuide/schedule-types.html (daylight saving time)
- EC2 Auto Scaling: autoscaling/ec2/userguide/autoscaling-service-linked-role.html, health-checks-overview.html, health-check-grace-period.html, asg-instance-refresh.html
- Aurora: AmazonRDS/latest/AuroraUserGuide/Concepts.AuroraHighAvailability.html, Aurora.Managing.FaultTolerance.html, Aurora.Overview.Endpoints.html; rds/latest/auroraextendedcontent/aurora-faq-availability-and-durability.html; AmazonRDS/latest/UserGuide/multi-az-db-clusters-concepts.html, USER_ModifyInstance.ApplyImmediately.html
- S3: AmazonS3/latest/userguide/object-lock.html, object-lock-configure.html, EventBridge.html, ev-events.html, access-control-block-public-access.html
- Step Functions: step-functions/latest/dg/concepts-input-output-filtering.html, state-choice.html, state-parallel.html, supported-services-awssdk.html, welcome.html
- Macie: macie/latest/user/discovery-results-repository-s3.html; GuardDuty: guardduty/latest/ug/how-malware-protection-for-s3-gdu-works.html
- CloudTrail and Athena: awscloudtrail/latest/userguide/cloudtrail-log-file-validation-intro.html; athena/latest/ug/cloudtrail-logs.html, query-examples-cloudtrail-logs.html; IAM: IAM/latest/UserGuide/id_users_remove.html
- EC2 and VPC: AWSEC2/latest/UserGuide/configuring-instance-metadata-service.html; vpc/latest/userguide/vpc-network-acls.html
- AWS Config: config/latest/developerguide/managed-rules-by-aws-config.html, select-resources.html
