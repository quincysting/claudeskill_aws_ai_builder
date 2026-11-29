---
name: aws-ai-builder
description: Pitfall rules, a review checklist and tested Python checks for AI workloads on AWS and the platform under them, drawn from hands-on builds that passed their checks while still broken. Covers Bedrock Converse, Guardrails and Knowledge Bases; agents on AgentCore, Bedrock Agents, Strands and MCP, with OBO tokens, JWT and Cedar; Textract, Comprehend, Transcribe, Lex, Personalize and Translate; SageMaker training, endpoints and MLOps; API Gateway, Lambda, SAM, CloudFront and Cognito; KMS signing, WAF, PII scans and record retention; data lakes, Lake Formation, DMS, MSK, Kinesis, Redshift and QuickSight; EKS, ECS and Batch; VPC and Transit Gateway networking; backups, resilience and incident response; and regulated financial-services builds. Use when designing, building, reviewing or debugging an AWS app, agent or pipeline, when an AWS call is cut off, times out or is denied, when auditing a config before deploy, or when working in a restricted or short-lived AWS account.
---

# AWS AI builder

These rules come from builds where the checks passed but the system was broken, so they cover what goes wrong in practice. For API details, load `aws-core:amazon-bedrock` (its AgentCore references included), `aws-core:aws-serverless`, `aws-core:aws-iam`, `aws-core:aws-observability` or `aws-core:aws-containers`, or read the AWS docs. For general agent design, use `agent-architect` (workflow or agent, which pattern), `agent-threat-modeler` (threat model and red team), `agent-eval-designer` (eval plans) or `agentcore-deployer` (container builds and multi-environment deploys); this skill holds the AWS-specific pitfalls. In a restricted or short-lived account, read `references/sandbox-accounts.md` first, and save code and config before anything tears down.

## Quick start

Ten rules that caught the most bugs:

1. Read `stopReason` on every Converse call. `max_tokens` means the reply was cut off, and the call still returns HTTP 200.
2. Treat model output as untrusted input: SQL, Cypher, HTML, labels, JSON, links, sums and tool arguments.
3. Budget timeouts from the outside in. A REST API's integration timeout is 29 s by default, so (connect + read) × attempts × sequential calls must stay under it.
4. Many update APIs replace the whole document (Lambda env vars, guardrails, gateway targets, agent runtimes, bucket notifications, lifecycle rules, task definitions). Read, merge, write, then wait for ready.
5. Test both sides: must-block and must-pass, answerable and unanswerable, permitted and denied.
6. Take identity from a verified token, never from the conversation or a tool argument. Each agent hop gets its own token for the next hop.
7. Put hard limits where every call passes (Cedar at the gateway, a read-only database role, a WAF rule, a Lake Formation grant), not in the prompt or the client.
8. Score models and agents against ground truth, with enough cases for the bar, and keep the dimensions you aren't tuning in the same run.
9. A check that a resource exists isn't a check that it works. Send real traffic, read the logs, restore the backup.
10. Make retries safe: idempotency tokens, conditional writes and deterministic job names, because S3, SQS, Lambda and Step Functions all deliver or retry more than once.

## Build a feature, an agent or a pipeline

1. Pick the pattern and open its reference (list below). For an agent, start at `references/agents-and-tools.md` section 1. For a regulated financial workload, read `references/financial-services.md` first.
2. Start from a bundled script if one fits (`references/scripts.md`). Otherwise start from the reference snippet.
3. Write the two-sided test set (and, for an agent or a model, the eval set) before tuning prompts, thresholds or policies.
4. Run each prompt variant at least 3 times and score it in code.
5. For an agent: inbound auth on every runtime and gateway, a token per hop, Cedar permits before ENFORCE, a guardrail, traces with the trace ID in the logs, and a cost ledger.
6. Run the matching audit script on the config before you deploy, and fix what it reports.
7. Before you ship, go through `references/review-checklist.md` for the parts you touched.

## Review an existing app, agent or pipeline

Go through `references/review-checklist.md` section by section. Report each failure with the file and line, or the console setting. Most audit scripts read an exported config or template and exit 1 on findings, so they also fit in CI (`references/scripts.md`).

## Debug by symptom

| Symptom | Usual cause | Read |
|---|---|---|
| Reply cut off mid-sentence, HTTP 200 | `maxTokens` too small, `stopReason` not checked | `models-and-prompts.md` |
| Lambda in a VPC hangs until timeout | No `bedrock-runtime` interface endpoint, or its security group blocks 443 | `network-and-iam.md` |
| AccessDenied for one model only | The role lacks that model's ARN, or a cross-Region profile's foundation model ARNs | `network-and-iam.md` |
| Guardrail has no effect | The app doesn't pass `guardrailConfig`, or uses an old version | `guardrails.md` |
| Every chat turn blocked after one bad turn | The whole history is re-checked, not just the newest turn in `guardContent` | `guardrails.md` |
| Answers with masked PII are discarded | `guardrail_intervened` treated as a block when the guardrail only masked | `guardrails.md` |
| A setting vanished after an update | The update request didn't carry the whole config | `serverless-apps.md`, `guardrails.md`, `agents-and-tools.md` |
| RAG answers "I don't know" to everything | Empty KB (no sync), floor copied from another store, or k too small | `rag-and-vectors.md` |
| RAG answers off-topic questions | No score floor, or no grounding rule in the prompt | `rag-and-vectors.md` |
| Agent loops on tools or never answers | No call cap, tool errors returned as empty success, or too many tools | `agents-and-tools.md` |
| Runtime says "entrypoint could not be found", or a module is missing | Zipped the folder instead of its contents, or dependencies not vendored | `agents-and-tools.md` |
| Agent forgets between turns or sessions | New agent per request, or Memory namespaces don't match | `agents-and-tools.md` |
| 401 or 403 at a runtime, gateway or API | Wrong layer: inbound JWT, outbound credential or upstream OAuth | `agent-security-and-identity.md` |
| Downstream agent accepts a forwarded user token | No per-hop OBO exchange, or `aud` not checked | `agent-security-and-identity.md` |
| Read-only tool blocked right after enabling policies | Cedar is default deny; no permit for that tool | `agent-security-and-identity.md` |
| Eval scores high but answers are wrong | Reference-free judges only, or a lenient custom scale | `agent-evals-and-observability.md` |
| Traces split or missing, logs not joined to traces | Two tracer providers, thread pools, or logging outside the span | `agent-evals-and-observability.md` |
| Moderation passes everything when a service fails | A failed moderator read as "not flagged" | `ai-services.md` |
| Firehose fails the whole batch | Transform response shape wrong | `data-for-agents.md` |
| Env var change wiped other settings | `UpdateFunctionConfiguration` replaces all variables | `serverless-apps.md` |
| Browser shows CORS errors | No CORS headers on errors, `Authorization` not allowed, or an authorizer on OPTIONS | `serverless-apps.md` |
| Step Functions succeeded, endpoint still Creating | CreateEndpoint has no `.sync`, so nothing polled | `training-and-pipelines.md` |
| Fine-tune "improved" but outputs got worse | Labels read by position, or the change is within noise | `training-and-pipelines.md` |
| Lex intent reachable without verification | The intent has no input context, and an intent without one is always eligible | `ai-services.md` |
| Receipt line items don't add up to the total | SUBTOTAL, TAX, gratuity or discount fields dropped | `ai-services.md` |
| SQS consumer logs KeyError 'Records' every visibility timeout | An `s3:TestEvent` message on a queue with no DLQ | `ai-services.md` |
| Duplicate rows after a Lambda or SQS retry | Random IDs, whole-batch retry, no conditional put | `ai-services.md` |
| Athena or Spectrum returns 0 rows after Firehose wrote files | The crawler made a partitioned table but registered no partitions | `data-platform.md` |
| Lake Formation grants change nothing | IAMAllowedPrincipals still holds Super, defaults cleared after the database existed, or hybrid access mode | `data-platform.md` |
| Auto-created MSK topics fail, or acks=all producers stall during restarts | Replication factor 3 and min ISR 2 on a 2-broker cluster | `data-platform.md` |
| A producer "sent" N records but the stream has fewer | No flush or result check; `FailedPutCount` ignored | `data-platform.md` |
| System tables such as `mysql.user` land in the lake bucket | A DMS selection rule of `%` for schema and table | `data-platform.md` |
| An overwrite job deleted other partitions | Spark static overwrite; set `partitionOverwriteMode=dynamic` | `data-platform.md` |
| TGI container never starts | SM_NUM_GPUS is 0, MAX_TOTAL_TOKENS isn't above the input limit, or HF_MODEL_ID is missing | `training-and-pipelines.md` |
| Custom-image endpoint never starts | No ECR policy for sagemaker.amazonaws.com, a broken tag, or 0 workers | `training-and-pipelines.md` |
| Training job fails at once | Hyperparameters outside the script's ranges, or channels on raw data; read FailureReason | `training-and-pipelines.md` |
| Every ID gets the same cached answer, HTTP 200 | The path parameter isn't a stage cache key | `serverless-apps.md` |
| Forecast beats the baseline in the notebook only | Same-day features, a scaler fitted on the whole series, or no naive baseline | `training-and-pipelines.md` |
| Batch jobs stay RUNNABLE | Compute environment INVALID, vCPU quota, or no route to ECR and S3 | `containers-and-compute.md` |
| Fan-out runs past TimeoutSeconds while Batch is idle | The Map's MaxConcurrency sets the pace, not maxvCpus | `containers-and-compute.md` |
| A second `kubectl apply` drops a service from the ALB | Two files define the same Ingress; use `group.name` | `containers-and-compute.md` |
| A task has a public IP but times out | It runs in a private subnet with no internet gateway route | `containers-and-compute.md` |
| Balance is stale after a write through DAX | Writes don't invalidate the query cache; the item TTL is 5 minutes | `containers-and-compute.md` |
| Recovery points are further apart than the schedule | The start window, daylight-saving shifts or overlapping rules | `resilience-and-operations.md` |
| An open GET returns the whole table though the item route needs IAM | Auth is set per method, and a sibling route has none | `serverless-apps.md` |
| Cognito authorizer returns 401 for a valid token | The method has OAuth scopes, so it needs the access token, not the ID token | `serverless-apps.md` |
| Only one message of each SQS batch is processed | The handler reads `Records[0]` with a batch size of 10 | `serverless-apps.md` |
| Message body cut at `&` between API Gateway and SQS | `MessageBody` isn't passed through `$util.urlEncode` | `serverless-apps.md` |
| Older S3 notification rules vanished | `PutBucketNotificationConfiguration` replaced the whole config | `serverless-apps.md` |
| VPC to VPC through Transit Gateway times out one way | A subnet route table lacks the other VPC's CIDR | `network-and-iam.md` |
| XSS padded past 16 KB gets 200 while a short one gets 403 | A body statement with OversizeHandling CONTINUE and no size rule | `security-and-compliance.md` |
| Attacks blocked at CloudFront succeed on the ALB's DNS name | The ALB accepts internet traffic directly | `security-and-compliance.md` |
| Offline verify of a KMS signature fails | PSS against PKCS1 mismatch, a split on the wrong dot, or a re-encoded file | `security-and-compliance.md` |
| Old-key signatures fail during a key rotation | The verifier holds only the new public key, or the signer switched first | `security-and-compliance.md` |
| Masked table still shows names and email addresses | Detect Sensitive Data was set to SSN only, or uses DETECT instead of a masking action | `security-and-compliance.md` |
| Raw files deleted before the ETL ran | A whole-bucket time expiry on the landing bucket | `security-and-compliance.md` |

## Scripts

Python 3.10+, standard library first; boto3 and the other libraries are imported only by the commands that need them. Exit codes: 0 when the checks pass, 1 for findings, 2 for bad arguments, unreadable input or a failed AWS call, so the audits can gate CI. `references/scripts.md` has the full table, what each one was tested against, and how to run the tests (`python -m pytest scripts`).

- Models and agents: `kb_rag.py`, `rrf_fusion.py`, `guardrail_checks.py`, `summarize_api.py`, `dynamodb_state.py`, `cypher_guard.py`, `jwt_authorizer.py`, `obo_exchange.py`, `policy_smoke_test.py`, `genai_telemetry.py`, `create_custom_evaluator.py`
- AI services and ML: `lex_bot_audit.py`, `textract_expense_rows.py`, `textract_form_consumer.py`, `reco_data_audit.py`, `forecast_eval.py`, `sagemaker_preflight.py`
- APIs and front ends: `apigw_rest_audit.py`, `sam_lint.py`, `cf_behavior_check.py`, `s3_event_wiring.py`, `presignup_allowlist.py`, `ddb_item_check.py`, `asl_lint.py`
- Security and compliance: `kms_sign_verify.py`, `waf_acl.py`, `lifecycle_audit.py`, `pii_scan.py`
- Data platform: `lf_permission_plan.py`, `msk_config_lint.py`, `dms_lake_config.py`, `firehose_ingest.py`, `firehose_transform.py`
- Containers, compute and resilience: `k8s_manifest_lint.py`, `ecs_taskdef.py`, `sfn_batch_fanout_check.py`, `resilience_audit.py`
- Networking: `tgw_route_plan.py`, `secure_sm_catalog.py`

## References

- `references/models-and-prompts.md`: Converse client and timeouts, stop reasons, error mapping, model swaps, prompt caching, prompt rules, untrusted output
- `references/guardrails.md`: ApplyGuardrail against `guardrailConfig`, multi-turn chat, masking against blocking, safe updates, versions and tiers, denied topics, logging
- `references/rag-and-vectors.md`: Retrieve then Converse, score meanings per store, hybrid search and RRF, ingestion, chunking, OpenSearch, Transcribe triggers
- `references/agents-and-tools.md`: picking a platform, the tool loop, AgentCore Runtime, Gateway, Memory, Code Interpreter and Browser, Strands, MCP, A2A and AG-UI, multi-agent patterns, shared state, human approval
- `references/agent-security-and-identity.md`: workload identity, JWT authorizers, outbound credentials, OBO exchange, validating JWTs, Cedar, OWASP agentic threats, PII between agents, MCP hardening, mandatory guardrails, audit
- `references/agent-evals-and-observability.md`: what to score, eval sets, custom judges, batch and online evaluation, tracing, sampling, regulated-data handling, cost attribution, alarms
- `references/ai-services.md`: Comprehend, Rekognition, Textract, Transcribe, Polly, Translate, Personalize and custom recommenders, Kendra and Lex: when to use each, async jobs, limits, fail-closed moderation, cost traps
- `references/training-and-pipelines.md`: SageMaker training jobs, LoRA and instruction fine-tuning, model registry, processing jobs, custom containers, endpoints and autoscaling, batch transform, forecasting evaluation, Step Functions for ML, cost
- `references/serverless-apps.md`: the front-end hardening list, API Gateway REST, SAM, CloudFront and Cognito, S3 events, replace-the-whole-document APIs, readiness waits, ECS behind an ALB
- `references/network-and-iam.md`: Bedrock and SageMaker in private subnets, endpoints, `aws:SourceVpce` Deny policies, Transit Gateway, application networking, Service Catalog
- `references/security-and-compliance.md`: KMS signing and rotation, audit trails, WAF rules and probes, PII discovery and masking, log processing for card data, record retention and Object Lock
- `references/data-for-agents.md`: which store holds what, DynamoDB memory, pgvector, graph stores and the Cypher guard, text-to-SQL guards, data for agents from the lake and streams
- `references/data-platform.md`: DMS to S3, Lake Formation, Glue and Athena, Firehose to Parquet and Redshift Spectrum, MSK, Redshift federation, caching and read replicas, QuickSight
- `references/containers-and-compute.md`: EKS with the load balancer controller, ECS task definitions and DAX, Step Functions and AWS Batch fan-out
- `references/resilience-and-operations.md`: backups and isolated vaults, Multi-AZ and Auto Scaling checks, incident response with CloudTrail, Athena and Config
- `references/financial-services.md`: regulated financial workloads: which requirement maps to which AWS controls and which reference holds the rules
- `references/scripts.md`: every script, what it checks, what it was tested against, and how to run the tests
- `references/review-checklist.md`: the checklist for reviews
- `references/sandbox-accounts.md`: restricted or short-lived accounts: save first, plan slow work, role limits, console and IDE traps, notebooks
