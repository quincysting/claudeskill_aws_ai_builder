# Security and compliance controls on AWS

Contents: sign and verify with KMS asymmetric keys, rotate a signing key, audit trails, AWS WAF rules that block what they claim, close the path around WAF, probe WAF from outside, Inspector findings and patching, find and mask PII in pipelines, encryption at rest for PII pipelines, card data and PCI DSS checks, record retention with lifecycle rules, Object Lock and vaults, doc sources. Agent identity, Cedar and PII between agents are in `agent-security-and-identity.md`; guardrail PII masking in `guardrails.md`; endpoint policies in `network-and-iam.md`; Firehose, Glue and Athena mechanics in `data-platform.md`; backups and recovery in `resilience-and-operations.md`; the regulatory map in `financial-services.md`. Scripts: `kms_sign_verify.py`, `waf_acl.py`, `pii_scan.py`, `lifecycle_audit.py`. Rules marked "observed in testing" come from running the patterns, not from the docs; the rest come from the docs listed at the end.

## Sign and verify with KMS asymmetric keys

- Choose the key spec and key usage before you create the key. Neither can change afterwards. RSA keys (`RSA_2048`, `RSA_3072`, `RSA_4096`) are for `SIGN_VERIFY` or `ENCRYPT_DECRYPT`, never both; ECC, ML-DSA and Ed25519 keys sign too.
- For RSA, KMS prefers `RSASSA_PSS_*`; the `RSASSA_PKCS1_V1_5_*` algorithms are there for compatibility. The signer picks the algorithm on every call and the verifier must use the same one. Pin it with the `kms:SigningAlgorithm` condition key. Some verifier libraries, python-rsa among them, support only PKCS #1 v1.5.
- `Sign` takes 0 to 4,096 bytes. For a larger message, hash it yourself and send `MessageType: DIGEST`; the signature is the same as RAW would give. Never send DIGEST with a message that isn't a digest.
- Verify offline with the public key. `GetPublicKey` returns base64 DER (SubjectPublicKeyInfo); convert it to PEM. The verifying party then needs no access to your account, and the private key never leaves KMS.
- Outside KMS, a public key ignores key policies, keeps working after you disable or delete the KMS key, and leaves no CloudTrail record. Retire a signing key by removing its PEM from every verifier, not by disabling the key.
- An unauthenticated endpoint that signs whatever it receives is a signing oracle. Put an authorizer in front of the signer and validate the payload schema before signing.
- A signature over the payload alone can be replayed, and it doesn't say which key signed. Sign a header with a key ID, an issue time and a nonce (JWS style), and have the verifier reject repeats.
- A failed verification is a 401 or 403, not a 5xx. A 502 makes callers read a forged request as a server fault.
- Scope `kms:Sign` to the key ARN. A signer role with `kms:Sign` on `*` can sign with any key in the account.
- With a payload-dot-signature wire format, split on the last dot: base64url has no dot. Splitting on a pattern such as `>.` breaks on a payload like `<fee>.5</fee>`.
- On Windows, PowerShell `>` re-encodes output (UTF-16, CRLF), which changes the signed bytes. Write signed files byte for byte.

```bash
aws kms create-key --key-spec RSA_4096 --key-usage SIGN_VERIFY --description "message signing"
aws kms get-public-key --key-id alias/message-signing --query PublicKey --output text | base64 -d > pub.der
openssl pkey -pubin -inform DER -in pub.der -out public_key.pem
openssl dgst -sha256 -sigopt rsa_padding_mode:pss -sigopt rsa_pss_saltlen:32 \
  -verify public_key.pem -signature sig.bin payload.xml          # RSASSA_PSS_SHA_256: 256-bit salt
```

`scripts/kms_sign_verify.py` signs (switching to DIGEST above 4,096 bytes), verifies against several PEMs and rotates the key behind a signer and verifier Lambda pair.

## Rotate a signing key

- Asymmetric keys don't take automatic rotation. Rotate by hand: create a new key, move the alias or the reference, and keep the old key enabled while anything signed with it still needs checking.
- Deploy the new public key to the verifier first, then switch the signer, and wait for `function_updated_v2` after each step. Give the verifier both PEMs during the change, or requests signed with the old key fail in the gap.
- `UpdateFunctionConfiguration` replaces all environment variables. Read, merge, write (`serverless-apps.md`).
- A PEM inside the code package means a redeploy per rotation. Python's `zipfile.writestr` stores files as mode 0600, which Lambda's non-root user can't read; set `external_attr = 0o644 << 16` with `create_system = 3` (observed in testing). Parameter Store or S3 avoids the redeploy.
- Without a key policy, `CreateKey` attaches the default policy: the account gets full access and IAM policies decide who may use the key. A new key that works with no IAM change usually means some role has `kms:Sign` on `*`; with a scoped policy, rotation needs an IAM update too.
- If a step after `CreateKey` fails, schedule the new key for deletion (7 to 30 days, default 30) rather than leave a billed key that nothing names.
- Archive retired public keys if old audit records may need to be checked again.

```bash
python kms_sign_verify.py rotate --signer signer-fn --verifier verifier-fn --alias message-signing-2 \
  --env-var SIGNING_KEY_ID --pem-name public_key.pem      # verifier first; any failure rolls both back
```

The command updates `$LATEST` only, so it refuses functions that have aliases: callers of an alias would keep the old code or key. For aliased functions, publish versions and move the aliases with your deployment tool, verifier first.

## Audit trails

- KMS calls are CloudTrail management events, but a trail can exclude KMS events, and a `WriteOnly` selector drops read events, which include cryptographic calls such as Encrypt and Decrypt. If key use is audit evidence, keep KMS read events in at least one trail.
- Turn on log file integrity validation. CloudTrail delivers a signed digest file every hour, and the digests chain, so a deleted or edited log file shows up.
- CloudTrail Lake closed to new customers on May 31, 2026, and AWS Audit Manager is no longer open to new customers. For a new setup, query trail logs in S3 with Athena.
- Agent token calls and guardrail evaluations are data events that need advanced event selectors (`agent-security-and-identity.md`, `guardrails.md`).
- An application audit log through Firehose, S3, a Glue crawler and Athena needs three fixes:
  1. turn on the new-line delimiter, or records that share a buffer land on one line and the JSON SerDe misreads them (observed in testing);
  2. use a Hive-style prefix (`logs/year=!{timestamp:yyyy}/...`), or the crawler names partitions `partition_0` to `partition_4` (observed in testing). A prefix with expressions needs an `ErrorOutputPrefix` containing `!{firehose:error-output-type}`;
  3. compute timestamps inside the handler. A `timestamp = time.time()` at module load makes a warm container log its cold-start time for every request.
- Log identifiers and outcomes, never payloads. Payment payloads, full events, presigned URLs with session tokens, card numbers and CVVs end up in CloudWatch otherwise, and a log group left at "Never expire" keeps them.

## AWS WAF rules that block what they claim

| Managed group | WCU | Notes |
|---|---|---|
| `AWSManagedRulesCommonRuleSet` (Core rule set) | 700 | XSS, LFI, RFI, EC2 metadata SSRF, size limits (`SizeRestrictions_BODY` blocks bodies over 8 KB), `NoUserAgent_HEADER` |
| `AWSManagedRulesSQLiRuleSet` | 200 | SQLi statements at Low sensitivity on query arguments, body, cookies and URI path, plus extended patterns |
| `AWSManagedRulesKnownBadInputsRuleSet` | 200 | Log4j, Java deserialization, `Host: localhost`, exploitable paths |
| `AWSManagedRulesAdminProtectionRuleSet` | 100 | URI paths reserved for administration; `/admin` got 403 (observed in testing) |

A web ACL holds at most 5,000 WCUs. It acts only after you associate it with the resource.

| Resource | Body inspection limit |
|---|---|
| AWS AppSync | 8 KB, fixed |
| Application Load Balancer | 8 KB by default, up to 64 KB |
| CloudFront, API Gateway, Cognito, App Runner, Verified Access, AgentCore Gateway | 16 KB by default, up to 64 KB in 16 KB steps |

- WAF forwards the whole request after inspecting only the first part of the body. `OversizeHandling` decides what happens past the limit: `CONTINUE` inspects what it has, `MATCH` treats the request as matching, `NO_MATCH` as not. The managed body rules use `CONTINUE`.
- A custom XSS rule with `CONTINUE` let an XSS payload after 20 KB of padding through with a 200, while the Core rule set blocked the same request through `SizeRestrictions_BODY` (observed in testing). Fix it with `MATCH` on every Body and JsonBody statement, a blocking size rule placed before the body rules, or by keeping the Core rule set.
- Replacing a managed group with one custom rule drops everything else in the group: URI-path XSS, LFI, RFI, metadata SSRF, size limits and bad-bot rules go with it. Add custom rules next to managed groups.
- Text transformations run in priority order before the match. Put `URL_DECODE` first, so `%3Cscript%3E` becomes `<script>`.
- The managed SQLi group looks for injection syntax: `?id=1' OR '1'='1` and a `UNION SELECT` got 403 while the bare keywords `select * from table1` got 200 (observed in testing). Blocking keywords needs a custom regex or string match, with false positives on searches.
- The Core rule set blocks requests with no User-Agent, so scripted clients and probes must send one.
- Put a new rule group in Count first (override the action), read sampled requests or the logs, then switch to Block.
- Rules run in priority order. A rule that blocks on a managed rule's label only sees labels from groups that ran before it, and an Allow rule ends evaluation for the requests it matches, so everything after it is skipped for them.
- Turn on WAF logging before an incident. Destination names start with `aws-waf-logs-` (Firehose, S3 or CloudWatch Logs), and `RedactedFields` keeps cookies and the `Authorization` header out of the logs.
- Add a rate-based rule per IP on login and API paths.

```json
{"Name": "blockBigBodies", "Priority": 0, "Action": {"Block": {}},
 "Statement": {"SizeConstraintStatement": {"FieldToMatch": {"Body": {"OversizeHandling": "MATCH"}},
   "ComparisonOperator": "GT", "Size": 16384, "TextTransformations": [{"Priority": 0, "Type": "NONE"}]}},
 "VisibilityConfig": {"SampledRequestsEnabled": true, "CloudWatchMetricsEnabled": true, "MetricName": "blockBigBodies"}}
```

Set `Size` to the body limit of the resource (8192 for an ALB at its default). `scripts/waf_acl.py audit` flags non-MATCH body inspection without such a guard, missing XSS or SQLi coverage, rules in Count and match statements without `URL_DECODE`.

## Close the path around WAF

- A web ACL on CloudFront sees only requests that pass through CloudFront. An internet-facing ALB behind it accepts the same attacks sent to its own DNS name, and they all returned 200 (observed in testing).
- Use one or more of these:
  1. allow ALB ingress only from the managed prefix list `com.amazonaws.global.cloudfront.origin-facing` and remove `0.0.0.0/0`. The list counts as many entries against the security group rule quota;
  2. have CloudFront add a secret custom header, and let the ALB forward only requests that carry it, with a default 403;
  3. use CloudFront VPC origins with an internal ALB, NLB or instance in private subnets;
  4. also attach a regional web ACL to the ALB.
- For API Gateway behind a custom domain (and for mutual TLS), disable the default `execute-api` endpoint; it answers 403 afterwards. Use a TLS 1.2 or later security policy, not TLS 1.0.

## Probe WAF from outside

- Probe only endpoints you own or are authorized to test, and probe the origin as well as the edge. A scanner that checks only the edge, with unpadded bodies, can't see the padding or origin bypasses.
- Don't follow redirects or use a proxy while probing: a redirect or a proxy's own 403 hides WAF's answer.

```bash
python waf_acl.py probe https://dxxxx.cloudfront.net                   # dry run: lists the 11 requests
python waf_acl.py probe https://dxxxx.cloudfront.net --send            # canaries must get 2xx or 3xx, attacks 403
python waf_acl.py probe http://internal-alb.example.com --send --skip admin_path,log4j_query
```

## Inspector findings and patching

- Agent-based EC2 scanning runs through SSM. Inspector rescans when an instance launches, when new software is installed and when a relevant CVE is added; it evaluates SSM inventory every 30 minutes by default. Private instances need endpoints for the Enhanced EC2 scanner (`inspector2-telemetry`, `s3`, `ssm`, `ssmmessages`).
- Deep inspection reports language packages (npm, pip) as well as OS packages. `yum update` fixes only OS packages, so it reports "Nothing to do" for critical findings in an application's npm dependencies, and it fixes nothing when run on the wrong instance.
- Fix at the artifact: update the lockfile, rebuild the AMI or image, and roll the Auto Scaling group with an instance refresh. OS patches go through Patch Manager (`AWS-RunPatchBaseline`).
- Deactivating a scan type loses access to its findings. Don't toggle Inspector to force a rescan; export a findings report to S3 if you need history.
- Alert on `Inspector2 Finding` events in EventBridge filtered on severity, and turn on ECR enhanced scanning for images.

```json
{"source": ["aws.inspector2"], "detail-type": ["Inspector2 Finding"], "detail": {"severity": ["CRITICAL"]}}
```

## Find and mask PII in pipelines

- Glue Detect Sensitive Data has four actions: `DETECT` (a findings column), `REDACT`, `PARTIAL_REDACT` and `SHA256_HASH`. Its global managed types are `PERSON_NAME`, `EMAIL`, `IP_ADDRESS` and `MAC_ADDRESS`; US types include `USA_SSN`, `CREDIT_CARD`, `PHONE_NUMBER` and `BANK_ACCOUNT`. There is no address or date-of-birth type, so drop or transform those columns yourself.
- The pattern list is the control. A job configured for SSN only passes every name and personal e-mail to analysts, with employer and city alongside; drop the columns analysts don't need.
- A plain SHA-256 of a low-entropy value such as an SSN can be reversed by trying every value. Use a secret salt or tokenization when you need joins.
- Redact before you drop when free text (a notes column) can repeat a dropped value.
- Check masking with aggregate SQL, so your notes and screenshots hold no PII:

```sql
SELECT count(*) AS rows_total,
       count_if(ssn = 'XXX-XX-XXXX') AS masked,
       count_if(regexp_like(ssn, '^[0-9]{3}-[0-9]{2}-[0-9]{4}$')) AS raw_left
FROM curated.credit_requests;
```

- Gate the release on a scan of the output, not on the job's configuration: `pii_scan.py scan --mode masked` fails on any PII left in any column. `--mode raw` compares the input with the job's `detection_parameters`.
- Read job runs, not the workflow: a Glue workflow run showed Completed while its ETL job had failed (observed in testing). Alert on `Glue Job State Change` events with FAILED or TIMEOUT.
- Pin the Glue version. On Glue 6.0 a Detect Sensitive Data job failed with `CAST_INVALID_INPUT` inside `EntityDetector`, and the same job on Glue 5.0 masked correctly (observed in testing).
- An S3 trigger on `s3:ObjectCreated:Put` misses multipart uploads, which the CLI uses for large files; use `s3:ObjectCreated:*`. When each upload starts a workflow run and the job allows one concurrent run, bursts fail with `ConcurrentRunsExceededException` (observed in testing); set the workflow's `MaxConcurrentRuns` to 1 or batch.
- Without job bookmarks, reruns read everything again and append duplicates; a rerun JDBC insert doubled its table (observed in testing). Use bookmarks, a staging table with an upsert, or a truncating `preactions` statement.
- For data already in S3, Macie runs automated sensitive data discovery. For logs, a CloudWatch Logs data protection policy masks matching values.

## Encryption at rest for PII pipelines

- Bucket default encryption applies to new uploads. Existing objects keep their encryption until rewritten; use a Batch Operations Copy job to re-encrypt in place.
- With SSE-KMS, turn on S3 Bucket Keys to cut KMS requests.
- AWS managed keys such as `aws/s3` have fixed key policies and can't be used from another account. For regulated data, use a customer managed key per data domain whose policy names the pipeline roles.
- A Glue security configuration encrypts three things separately: S3 output (SSE-S3 or SSE-KMS), CloudWatch Logs (SSE-KMS) and job bookmarks (CSE-KMS). Turn on all three for PII pipelines: Glue error logs can print values from the data (observed in testing).
- CloudWatch Logs encryption needs a key whose policy allows `logs.<region>.amazonaws.com`, and the job role needs `logs:AssociateKmsKey`, or continuous logging turns off. Log groups move to `/aws-glue/jobs/<config>-role/<role>/output` and `/error`, so metric filters and alarms on the old groups stop seeing the job.
- `UpdateJob` resets every field you leave out. Send the whole job definition with the new `SecurityConfiguration`.
- Give Glue connections a Secrets Manager reference (`SECRET_ID`), not a password: anyone with `glue:GetConnection` can read a stored one. The same goes for job arguments such as `--es_pass`, which anyone with `glue:GetJob` can read.
- Turn on Require SSL connection (`JDBC_ENFORCE_SSL`). Without it Glue ignores SSL failures and connects anyway.
- Athena results are copies of the data. Use a workgroup-enforced, encrypted results location with its own lifecycle expiry.

```bash
python pii_scan.py audit-glue --bucket-encryption enc.json --kms-key-arn arn:aws:kms:us-east-1:111122223333:key/... \
  --security-config sc.json --job job.json --expected-config pipeline-sc --connection conn.json
```

## Card data and PCI DSS checks

- Keep card data out of logs, caches and analytics copies. Mask a PAN to its last four digits where it must appear; `pii_scan.py scrub` does this for every Luhn-valid 13 to 19 digit window, including a card inside a longer digit run.
- Never store a CVV, and never use one as a chat credential. Authenticate through the bank's own identity flow, and turn on slot obfuscation for card slots in Lex.
- Store a transaction reference in operational stores, not the raw card row.
- In accounts that hold cardholder data, enable the Security Hub CSPM PCI DSS v4.0.1 standard and the AWS Config conformance pack for PCI DSS 4.0. They check configuration only; scope and assessment stay with you (`financial-services.md`).

## Record retention with lifecycle rules

- Transitions follow the waterfall: Standard to Standard-IA, Intelligent-Tiering, One Zone-IA, Glacier Instant Retrieval, Glacier Flexible Retrieval, Deep Archive, always to a colder class. One Zone-IA can't go to Glacier Instant Retrieval.
- Minimum storage durations are 30 days (Standard-IA, One Zone-IA), 90 (Glacier Instant and Flexible Retrieval) and 180 (Deep Archive). One rule can't move an object out of a class before its minimum; Glacier Instant Retrieval at day 4 means Deep Archive no earlier than day 94. Deleting earlier still bills the minimum.
- `Days` may be 0, but an object moved to IA early is billed for 30 days there.
- Since September 2024, objects under 128 KB don't transition by default. Add `ObjectSizeGreaterThan`, or compact small files.
- On a versioned bucket, `Expiration` only adds a delete marker. Add `NoncurrentVersionExpiration`, or old versions stay forever.
- A date-based action keeps applying after the date: an expiration date in the past deletes every new object as it arrives.
- `AbortIncompleteMultipartUpload` can't be used in a rule with a tag filter.
- A time-based expiry on a landing bucket deletes raw files whether or not the ETL processed them. If the job fails for longer than the expiry, records are lost; expire a `processed/` prefix or a tag the job sets.
- Reconcile row counts with the source on every load. A table of exactly 1,048,575 rows is a sign that the extract passed through a spreadsheet, whose sheets stop at 1,048,576 rows including the header.
- Lifecycle rules don't enforce retention: anyone with `s3:PutLifecycleConfiguration` can shorten them. Use Object Lock for records that must survive.

```bash
python lifecycle_audit.py audit --config lifecycle.json --min-retention-days 2555 --max-retention-days 3650
python lifecycle_audit.py audit --bucket example-landing-bucket --landing
```

## Object Lock and vaults

- Object Lock works only with versioning, and it protects object versions, not keys: a simple DELETE still adds a delete marker, and a new upload creates a new version.
- Compliance mode: no user, root included, can delete a locked version or shorten its retention until it ends. Governance mode: principals with `s3:BypassGovernanceRetention` can, by sending `x-amz-bypass-governance-retention: true`, and the S3 console sends that header by default. Try retention settings in governance mode, then move to compliance mode.
- A legal hold has no end date and stays until someone with `s3:PutObjectLegalHold` removes it, independent of the retention period.
- Set a default retention on the bucket, and bound per-object periods with the `s3:object-lock-remaining-retention-days` condition key.
- Cohasset Associates assessed Object Lock, and AWS Backup Vault Lock, for SEC 17a-4, CFTC and FINRA environments. That covers the features, not your configuration.
- A "vault" bucket without Object Lock is a bucket that anyone with `s3:DeleteObject` can empty. Deny `s3:PutBucketObjectLockConfiguration` and `s3:BypassGovernanceRetention` outside the pipeline role with an SCP.
- A copy step that swallows its error and then deletes the source loses data. Compare checksums before deleting the original.
- For backups, use AWS Backup Vault Lock in compliance mode or a logically air-gapped vault, with a customer managed key and copies to another account and Region. Once the grace time ends, a compliance-mode lock can't be removed by anyone, AWS included. Restore testing is in `resilience-and-operations.md`.

## Doc sources

- KMS: kms/latest/APIReference/API_Sign.html, API_CreateKey.html, API_ScheduleKeyDeletion.html; kms/latest/developerguide/symm-asymm-choose-key-spec.html, offline-public-key.html, rotate-keys-manually.html, logging-using-cloudtrail.html
- CloudTrail: awscloudtrail/latest/userguide/cloudtrail-log-file-validation-digest-file-structure.html, cloudtrail-additional-cli-commands.html; Audit Manager: audit-manager/latest/userguide/pci-v4.html (availability notice)
- Firehose: firehose/latest/dev/s3-prefixes.html
- WAF: waf/latest/developerguide/web-acl-setting-body-inspection-limit.html, waf-oversize-request-components.html, aws-managed-rule-groups-baseline.html, aws-managed-rule-groups-use-case.html, aws-waf-capacity-units.html, web-acl-rule-group-settings.html, logging-destinations.html
- CloudFront: AmazonCloudFront/latest/DeveloperGuide/restrict-access-to-load-balancer.html, LocationsOfEdgeServers.html; API Gateway: apigateway/latest/developerguide/rest-api-mutual-tls.html
- Inspector: inspector/latest/user/scanning-ec2.html, deactivate-scans.html; eventbridge/latest/ref/events-ref-inspector2.html
- Glue: glue/latest/dg/sensitive-data-managed-data-types.html, sensitive-data-fine-grained-actions.html, encryption-security-configuration.html, monitor-continuous-logging.html, connection-properties.html; glue/latest/webapi/API_UpdateJob.html
- S3: AmazonS3/latest/userguide/bucket-encryption.html, lifecycle-transition-general-considerations.html, intro-lifecycle-rules.html, lifecycle-expire-general-considerations.html, object-lock.html; AmazonS3/latest/API/API_Transition.html
- Macie: macie/latest/user/data-classification.html; Security Hub: securityhub/latest/userguide/pci-standard.html; Config: config/latest/developerguide/operational-best-practices-for-pci-dss-v4-including-global-resource-types.html
- AWS Backup: aws-backup/latest/devguide/vault-lock.html, logicallyairgappedvault.html
