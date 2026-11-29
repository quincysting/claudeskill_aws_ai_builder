# Scripts

Contents: how the scripts work, running the tests, models and agents, AI services and ML, APIs and front ends, security and compliance, data platform, containers, compute and resilience, networking.

## How the scripts work

- Python 3.10+, standard library first. boto3 (or neo4j, numpy, pandas, PyYAML) is imported only by the commands that need it, so the offline checks run without it.
- Offline commands read an exported config, template, manifest or document and print findings. Commands that call AWS need credentials, and their help says so.
- Exit codes: 0 when the checks pass, 1 when a check fails or there are findings, 2 for bad arguments, unreadable input or a failed AWS call. An audit script can gate a CI step on its own.
- The command-line scripts all take `--help`. Five are libraries or Lambda handlers you import or deploy instead: `dynamodb_state.py`, `firehose_transform.py`, `genai_telemetry.py`, `jwt_authorizer.py` and `obo_exchange.py`.
- Each script's docstring has the functions, the CLI with examples, and its test command.

## Running the tests

From the skill folder: `python -m pytest scripts`. The tests make no calls to AWS. They run at three levels:

1. Unit tests with fake AWS clients, including botocore's request models where a script builds API requests.
2. End to end through the CLI: each script runs as a subprocess on sample inputs under `scripts/fixtures/`, and the tests check the exit code and the key output lines for passing, failing and bad input.
3. AWS paths against moto's local emulation, with fake credentials set only inside the test, for the services moto supports.

`test_skill_integrity.py` checks the skill itself: every script is listed here and has tests, every reference is listed in `SKILL.md`, every CLI starts, and the docs hold no account IDs, local paths or long dashes.

Bedrock runtime calls (Converse, ApplyGuardrail, Retrieve) and AgentCore calls have no moto emulation, so those paths are tested with fakes only. None of the scripts has been run against a real account by these tests: try them on a test account first.

## Models and agents

| Script | What it does |
|---|---|
| `kb_rag.py` | Retrieve then Converse for managed and vector KBs; answerable, unanswerable and cut-off checks |
| `rrf_fusion.py` | Reciprocal rank fusion of keyword and vector result lists, as a function or from two JSON files |
| `guardrail_checks.py` | Must-block and must-pass prompts through ApplyGuardrail; `guardrail_blocked` tells a block from masking |
| `summarize_api.py` | A hardened API Gateway + Lambda + Converse handler (CORS from `ALLOW_ORIGIN`), and `check-model` |
| `dynamodb_state.py` | Conditional, versioned agent checkpoints and a capability registry in DynamoDB |
| `cypher_guard.py` | Read-only guard for model-generated Cypher; exit 0 allowed, 1 rejected |
| `jwt_authorizer.py` | API Gateway Lambda authorizer: pinned RS256, signature before claims, fail-closed checks |
| `obo_exchange.py` | RFC 8693 token exchange per hop, with the `sub`, `aud` and scope checks |
| `policy_smoke_test.py` | Allow and deny cases through an AgentCore gateway (`fixtures/policy_cases.example.json`); reads both denial forms, and anything but a JSON-RPC result never counts as allow |
| `genai_telemetry.py` | OTel GenAI usage attributes, cost per call with cache split, best-effort telemetry writes |
| `create_custom_evaluator.py` | Checks and creates AgentCore custom LLM judges |

## AI services and ML

| Script | What it does |
|---|---|
| `lex_bot_audit.py` | Audits a Lex V2 bot export and its Lambda source: slot obfuscation, ungated intents, CVV and PIN slots, short contexts, event logging, `and`-joined DynamoDB conditions |
| `textract_expense_rows.py` | AnalyzeExpense responses to receipt and line-item rows, with total, charge and money-parsing checks; offline or live on S3 |
| `textract_form_consumer.py` | S3, SQS, Textract FORMS and DynamoDB consumer: acks the S3 test event, writes once per object version, keeps every checkbox, flags low-confidence fields; the CLI masks values |
| `reco_data_audit.py` | Recommender data and output checks: ID ranges, leakage, single-class labels, pickled .npy files, already-rated picks, oversized items |
| `forecast_eval.py` | One-step forecasts against the naive baseline (RMSE, MAE, MAPE, MASE), exit 1 when the model doesn't beat it, and a leak check for feature functions |
| `sagemaker_preflight.py` | Offline checks of a model container (TGI token and GPU settings, both input-token names set, worker counts, empty values, image tag), an ECR pull policy for SageMaker, and hyperparameter ranges |

## APIs and front ends

| Script | What it does |
|---|---|
| `apigw_rest_audit.py` | Audits a REST API export, stage and web ACL: open or API-key-only methods next to protected ones, validators, shared backends, TLS, logging, throttling, WAF |
| `sam_lint.py` | Lints a SAM stack and its handlers: open methods, SQS bodies not urlEncoded, `Records[0]` batches, undefined names, env vars, DLQs, subscriptions, Catch, threshold drift; simulates Choice routing |
| `cf_behavior_check.py` | Which CloudFront behavior serves a path; lints path patterns and TTLs; builds behaviors and cache policies |
| `s3_event_wiring.py` | Shows, merges and traces S3 event notifications: overlaps, invoke permission, loops, without wiping the other rules |
| `presignup_allowlist.py` | Cognito pre sign-up trigger with an email-domain allow-list and no auto-verify, plus a CLI to try it |
| `ddb_item_check.py` | Checks a hand-made DynamoDB item against the key schema and sampled items, and builds a conditional put-item |
| `asl_lint.py` | Lints a state machine: unreachable states, loops without TimeoutSeconds, Choice without Default, CreateEndpoint with no later Wait |

## Security and compliance

| Script | What it does |
|---|---|
| `kms_sign_verify.py` | KMS asymmetric signing (DIGEST above 4 KB), offline verify against several public keys, and a verifier-first key rotation with rollback |
| `waf_acl.py` | Builds XSS and SQLi rules, audits a web ACL (coverage, oversize bypass for body, cookies and headers, labels, rule order, Allow placement), and probes your own endpoint (a dry run unless `--send`) |
| `lifecycle_audit.py` | Audits S3 lifecycle rules: the storage-class waterfall, minimum durations, the retention floor and ceiling, landing expiry, small objects |
| `pii_scan.py` | Finds PII left after masking (CSV or Parquet), checks Glue detection parameters, scrubs SSNs and card numbers, and audits saved Glue and S3 encryption settings |

## Data platform

| Script | What it does |
|---|---|
| `lf_permission_plan.py` | Lake Formation permissions as code: plan, audit and apply grants from a JSON spec |
| `msk_config_lint.py` | Lints an MSK provisioned cluster's configuration and security before you apply it |
| `dms_lake_config.py` | Offline config helpers for DMS full load plus CDC into an S3 data lake |
| `firehose_ingest.py` | Firehose producer and S3 prefix checks for a JSON to Parquet lake read by Glue and Redshift Spectrum |
| `firehose_transform.py` | Firehose transform Lambda with the right response shape and date partition keys |

## Containers, compute and resilience

| Script | What it does |
|---|---|
| `k8s_manifest_lint.py` | Cross-file manifest lint for the AWS Load Balancer Controller (shared Ingress, selectors, ports, placeholders, tags), and an ALB path probe |
| `ecs_taskdef.py` | New task-definition revision payload, a task-definition lint (DAX endpoints, secrets in env, roles, tags, logs), and a public-IP-in-private-subnet check |
| `sfn_batch_fanout_check.py` | Step Functions Map plus Batch lint, a `Ref::` cross-check against the job definition, and waves and wall time against TimeoutSeconds |
| `resilience_audit.py` | ALB, Auto Scaling and Aurora single points of failure and AWS Backup gaps, with the worst-case RPO from start windows and daylight-saving shifts |

## Networking

| Script | What it does |
|---|---|
| `tgw_route_plan.py` | Plans and applies hub-and-spoke Transit Gateway routes; refuses overlaps, missing attachments and foreign routes |
| `secure_sm_catalog.py` | VPC endpoint checks, ECR endpoint gaps (private DNS on both ECR endpoints), endpoint-only Deny policies and a policy audit |
