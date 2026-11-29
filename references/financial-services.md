# Financial services overlay

Contents: how to use this overlay, requirement map, cardholder data and PCI DSS scope, record retention, KYC and document intake, open finance and partner APIs, money movement and ledgers, secrets and credentials, staff and customer identity, customer data in data lakes, customer notifications, operational resilience, fraud and credit model governance, data residency, audit evidence, generative AI on regulated data, doc sources. Statements about AWS behaviour come from the docs listed at the end; the rest are design rules for regulated workloads.

## How to use this overlay

This file maps requirements that regulated financial workloads usually carry to the AWS controls that support them, and names the reference that holds the rules. It isn't legal advice, and passing these checks doesn't make a design compliant: scope, interpretation and sign-off belong to your compliance team, assessor or regulator. AWS's own attestations (the PCI DSS Attestation of Compliance as a Level 1 service provider, SOC reports and others) are in AWS Artifact; they cover AWS's side of the shared responsibility model, not your configuration.

Start a review with the map, then read the sections for the requirements that apply. A deployment check that finds the resources present says nothing about whether the control works, so test each control with a request it must refuse.

## Requirement map

| Requirement | AWS controls | Rules in |
|---|---|---|
| PCI DSS scope (the cardholder data environment) | Separate accounts or VPCs for card systems, tokenization, customer managed KMS keys, Security Hub CSPM PCI DSS v4.0.1 standard, Config PCI DSS 4.0 conformance pack | `security-and-compliance.md`, `network-and-iam.md` |
| Card and personal data out of logs and analytics | Metadata-only logging, Glue Detect Sensitive Data, PAN masking, CloudWatch Logs data protection, Lex slot obfuscation, Macie on S3 | `security-and-compliance.md`, `serverless-apps.md` |
| Key management | Customer managed keys with key policies that name roles, `kms:SigningAlgorithm`, CloudTrail KMS events, manual rotation for asymmetric keys | `security-and-compliance.md` |
| Message integrity for payment APIs | KMS `SIGN_VERIFY` keys, offline verification, key ID, issue time and nonce in the signed header | `security-and-compliance.md` |
| Record retention (books and records) | S3 Object Lock compliance mode, legal holds, lifecycle rules, AWS Backup Vault Lock | `security-and-compliance.md`, `resilience-and-operations.md` |
| Data minimisation and disposal | Lifecycle expiration (current and noncurrent versions), column drops, Athena result expiry | `security-and-compliance.md`, `data-platform.md` |
| KYC documents | Textract, Comprehend `DetectPiiEntities`, encrypted intake bucket, human review for low confidence | `ai-services.md`, `security-and-compliance.md` |
| Open finance and partner APIs | An authorizer on every method, ownership checks, mutual TLS on a custom domain, default endpoint off, usage plans per partner, WAF rate rules, access logs | `serverless-apps.md`, `agent-security-and-identity.md`, `security-and-compliance.md` |
| Balances, ledgers and orders | Conditional and transactional writes, idempotency keys, exact money types | `data-platform.md`, `data-for-agents.md` |
| Credentials and secrets | Secrets Manager references, ECS `secrets`, IAM database authentication, instance and task roles | `security-and-compliance.md`, `containers-and-compute.md` |
| Staff and customer identity | IAM Identity Center for staff, Cognito user pools with verified sign-up, MFA, token revocation | `agent-security-and-identity.md`, `serverless-apps.md` |
| Least privilege on customer data | Lake Formation column and row permissions, data filters, scoped grants | `data-platform.md` |
| Customer notifications | Approval workflow, opt-out lists, AWS End User Messaging | `serverless-apps.md` |
| Operational resilience | Multi-AZ, backup copies to another account and Region, restore testing, Backup Audit Manager reports | `resilience-and-operations.md` |
| Fraud and credit model governance | Model Registry approvals, model cards, Clarify bias and explainability, Model Monitor with data capture | `training-and-pipelines.md` |
| Data residency | Control Tower Region deny, SCPs on `aws:RequestedRegion`, Geographic cross-Region inference for Bedrock | `network-and-iam.md`, `models-and-prompts.md` |
| Audit evidence | CloudTrail with integrity validation, AWS Config, Security Hub CSPM, AWS Artifact | `security-and-compliance.md` |
| Vulnerability management | Inspector for EC2, ECR and Lambda; patching at the artifact | `security-and-compliance.md`, `containers-and-compute.md` |
| Web application protection | WAF managed groups, oversize handling, origin lock-down | `security-and-compliance.md` |

## Cardholder data and PCI DSS scope

- Shrink the scope before you secure it. Keep the PAN in one tokenization store and give every other system a token or a transaction reference. A fraud pipeline that writes raw transaction rows to DynamoDB puts PAN, merchant and amount in that table.
- Anything that stores, processes or logs card data joins the scope: CloudWatch Logs that print an intent or a row, a Lex bot that collects a card number, a DynamoDB table that keeps it, an analytics database loaded from card logs.
- Never store a CVV or ask for one as a chat credential. PCI DSS requirement 3.3.1 forbids keeping sensitive authentication data after authorization.
- Encrypt in transit to the database too: Require SSL on Glue connections, and `require_secure_transport` on Aurora MySQL. Serve banking pages through an HTTPS listener with an ACM certificate and an 80-to-443 redirect, never plain HTTP.
- Use customer managed keys where you must show key-level control. AWS managed and AWS owned keys can't carry your key policy or separate key admins from data users, and decrypts with an AWS owned key don't appear in your CloudTrail.
- In accounts with cardholder data, enable the Security Hub CSPM PCI DSS v4.0.1 standard (it can run next to v3.2.1 while you move) and the Config PCI DSS 4.0 conformance pack. They test configuration, not process.

## Record retention

- For records with a regulatory retention period, write them to a bucket with Object Lock in compliance mode and a default retention from your record schedule. Cohasset Associates assessed S3 Object Lock and AWS Backup Vault Lock for SEC 17a-4, CFTC and FINRA environments.
- Set both ends of the schedule: a minimum through Object Lock and a maximum through lifecycle expiration. An archive with no expiration keeps card data forever.
- Lifecycle rules alone aren't retention, because a role with `s3:PutLifecycleConfiguration` can shorten them. Keep vault copies in a separate account with their own key.
- Keep a source sequence number or row hash, and reconcile counts per load. Dropping the sequence column removes the only way to prove completeness row by row, and an extract that passed through a spreadsheet silently stops at its row limit.
- Use legal holds for litigation; they last until removed, whatever the retention date.

## KYC and document intake

- Textract `AnalyzeID` reads only US passports and US driver's licenses. Other identity documents need `AnalyzeDocument` with queries, and a human check (`ai-services.md`).
- A queue consumer without a dead-letter queue retries a poison message until it expires; one test event looped for four days (observed in testing). Whole-batch retries with random IDs write duplicates. Use a redrive policy, partial batch responses with deterministic IDs and conditional puts, and route low-confidence or failed validations to review.
- Expire raw scans once processed, encrypt the bucket, queue and table with customer managed keys, and log field issue codes, never field values.
- `uuid1()` IDs embed the host and the time; derive IDs from the object key and version instead.

## Open finance and partner APIs

- Put an authorizer on every method. An unauthenticated `GET /items` that scans the whole table publishes every customer's balances.
- Check ownership on every request: map the caller (Cognito `sub`, IAM ARN, partner certificate) to the accounts it may read, and answer 404 otherwise. Taking the customer ID from the path or the session without that check lets any signed-in user read any account (BOLA, IDOR).
- Customers authenticate with a user pool or OIDC (JWT or Lambda authorizer). Partners get per-partner IAM roles, or mutual TLS on a custom domain with the default `execute-api` endpoint disabled so the certificate check can't be bypassed.
- Keep partner consent (partner, customer, scopes, expiry) as data the authorizer reads on every call, so a revocation applies to the next request.
- Scope invoke permissions to `<api>/<stage>/<verb>/<path>`, and scope the Lambda permission's `--source-arn` to the method, not `*/*`. `AmazonAPIGatewayInvokeFullAccess` grants invoke on every API in the account.
- Use a TLS 1.2 or later security policy, per-partner usage plans and throttles, a WAF rate rule, and JSON access logs.
- Validate request bodies with a model, and send exact CORS origins rather than `*`.

## Money movement and ledgers

- Never read a balance, compute, then write it back: two concurrent deposits lose one. Write the balance change and the ledger row in one `TransactWriteItems`, with `ConditionExpression balance >= :amt` on withdrawals.
- Validate amounts as positive and within limits on the server. Without that, a negative deposit is a withdrawal and a negative transfer pulls money from the target.
- Use time-ordered unique IDs with `attribute_not_exists`. Transaction IDs from `randint(0, 10000)` collide and overwrite statement lines, about half the time by roughly 118 transactions per account.
- Store money as decimal or integer minor units, never float or text.
- Show balances from strongly consistent reads. A DAX query cache can serve a balance up to its TTL old, and an API cache keyed without the customer or company ID serves another customer's data.
- Order and trade pipelines need idempotent producers with acknowledgements, commits after the write, and checks on batch put failures. Details are in `data-platform.md`.

## Secrets and credentials

Each place below is readable by anyone with the matching describe or get permission:

| Where the credential sits | Who can read it | Use instead |
|---|---|---|
| Launch template user data, written to `.env` | `ec2:DescribeLaunchTemplateVersions`, and every template version keeps it | Read the secret at boot with the instance role, or RDS IAM authentication |
| ECS task environment variable | `ecs:DescribeTaskDefinition`, and every revision copies it | The container definition's `secrets` with a Secrets Manager `valueFrom` |
| Glue job argument or connection password | `glue:GetJob`, `glue:GetConnection`, the run's input arguments | `SECRET_ID` on the connection, or a secret read in the script |
| Application source, shell history, `config.txt`, `~/.bashrc`, a decrypted `key.pem` | Anyone on the host or with the repository | Secrets Manager or Parameter Store read at run time by the role |
| Browser JavaScript that builds `Authorization: Basic` for a search cluster's master user | Anyone who opens the page | A backend that signs requests with an IAM role, or a read-only mapped role |

- Rotate anything that was exposed, and give each consumer its own database user. An application and its federated analytics queries running as the master user both get full DDL and DML.
- Scope `secretsmanager:GetSecretValue` to the one secret ARN, not `*`.

## Staff and customer identity

- Staff sign in through IAM Identity Center or federation, not IAM users with console passwords shared in one secret.
- A pre sign-up trigger that auto-confirms everyone lets anyone register, and auto-verifying the e-mail allows an alias takeover. Use invitations or an allow-list, verified contact details and MFA.
- On app clients, keep token revocation and prevent-user-existence-errors on, allow only SRP and refresh flows for browser clients, and keep admin auth flows on server-side clients.

## Customer data in data lakes

- Replicate only business schemas. A `%`/`%` DMS selection rule copies `mysql.user` (credential hashes), `performance_schema` and `sys` into the lake.
- Use Lake Formation column and row permissions, or data filters, so analysts don't see every customer's details. A grant option re-delegates everything granted, so give delegating roles a narrower resource.
- Encrypt replication in transit: DMS endpoints with SSL mode none send credentials and data in clear inside the VPC.

## Customer notifications

- Approve outbound content before it reaches customers. A sentiment threshold is not an approval step; use a human approval (Step Functions `waitForTaskToken`) and an audit log of who sent what.
- Make sends idempotent with a per-recipient ledger, so a retry can't text a customer twice.
- Amazon Pinpoint reached end of support on October 30, 2026; send SMS and voice through AWS End User Messaging, with configuration sets and opt-out lists.

## Operational resilience

- Prove recovery, don't assert it: run restore tests, copy backups to another account and Region, lock the vault with a customer managed key, and check that the backup window can meet the stated recovery point objective. `resilience-and-operations.md` holds the backup, restore testing and health check rules.
- Size replication for the failure you must survive. A Kafka cluster in two AZs with replication factor 2 and minimum in-sync replicas 1 keeps one copy after a broker loss; use three AZs, factor 3 and minimum 2. Run CDC replication instances Multi-AZ.

## Fraud and credit model governance

- Register every model that makes or informs a decision, with its data version and an approval step. A model trained once from a notebook, with no data capture or monitor, drifts on new fraud patterns unnoticed.
- Use the Model Registry approval status as the deployment gate, a model card for intended use and limits, a Clarify bias and explainability report, and Model Monitor on captured inference data. Deploy from a pipeline with its own role, not from a notebook.
- Gate on a metric against a baseline, so a model worse than a naive forecast can't be published, and use ranking metrics for recommenders.
- Keep decision thresholds in configuration and log the model version and inputs with each decision, so a credit decision can be explained later.
- Investment recommendations can fall under suitability rules such as MiFID II or Reg BI. Involve compliance before shipping one.

## Data residency

- Deny unapproved Regions at the organization level: Control Tower's data residency controls (Region deny) or an SCP on `aws:RequestedRegion`.
- Bedrock Geographic cross-Region inference routes within a geography (US, EU, APAC) and needs every destination Region allowed in your SCPs. Global cross-Region inference routes to any supported commercial Region and needs `aws:RequestedRegion` "unspecified" allowed. For residency requirements, use Geographic profiles.
- Check every copy path against the allowed Regions: backup copies, S3 replication, multi-Region KMS keys and cross-Region inference all move data or key material.

## Audit evidence

- An organization trail with log file integrity validation, KMS read events kept, and data events where you need them; AWS Config recording; and Security Hub CSPM standards. See `security-and-compliance.md` for the event-selector traps.
- For new accounts, plan without CloudTrail Lake (closed to new customers since May 31, 2026) and AWS Audit Manager (no longer open to new customers).
- Log who produced and consumed regulated streams (broker and authorizer logs), and keep API access logs and WAF logs for partner APIs.
- When a Redshift materialized view sits on a data-lake table, Lake Formation permission changes aren't checked when the view is queried, so grants on the view are the control.

## Generative AI on regulated data

- Model invocation logging keeps the unmasked prompt even when a guardrail masks the reply, and API Gateway data tracing writes whole bodies to CloudWatch. Restrict, encrypt and expire both, or turn them off (`guardrails.md`).
- Mask PII at every agent handoff and keep identity in verified tokens (`agent-security-and-identity.md`).
- A chatbot over card services is in PCI scope if card data can reach it, so the cardholder data rules above apply to its logs, session attributes and knowledge base.

## Doc sources

- AWS Artifact and PCI: audit-manager/latest/userguide/PCI.html (AOC in AWS Artifact), audit-manager/latest/userguide/pci-v4.html (availability notice); securityhub/latest/userguide/pci-standard.html; config/latest/developerguide/operational-best-practices-for-pci-dss-v4-including-global-resource-types.html
- S3 Object Lock: AmazonS3/latest/userguide/object-lock.html; AWS Backup Vault Lock: aws-backup/latest/devguide/vault-lock.html (Cohasset assessments)
- Textract: textract/latest/dg/how-it-works-identity.html
- API Gateway: apigateway/latest/developerguide/rest-api-mutual-tls.html, http-api-disable-default-endpoint.html
- Control Tower: controltower/latest/controlreference/data-residency-controls.html
- Bedrock: bedrock/latest/userguide/cross-region-inference.html
- CloudTrail: awscloudtrail/latest/userguide/cloudtrail-log-file-validation-digest-file-structure.html; CloudTrail Lake availability notice in the CreateEventDataStore reference
- KMS: kms/latest/APIReference/API_CreateKey.html (multi-Region keys)
- Redshift: redshift/latest/dg/materialized-view-query.html
- AWS Backup: aws-backup/latest/devguide/logicallyairgappedvault.html
- SageMaker: wellarchitected/latest/machine-learning-lens/mlops06-bp02.html (model governance)
- Pinpoint: pinpoint/latest/developerguide/sdk-general-information-section.html (end of support)
