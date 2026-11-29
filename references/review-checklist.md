# Review checklist for an AWS AI app and the platform under it

Go through the sections that apply, and report each failing item with the file, line or setting. The reference named under each section has the details and the doc sources.

Sections: model calls, prompts and output, guardrails, retrieval, API and front end, agents and tools, agent identity and policy, memory and shared state, evaluation and observability, data stores for agents, AI services, data platform, streaming, network and IAM, async work and pipelines, ML endpoints, containers and resilience, security and compliance, evaluation and cost.

## Model calls
- [ ] Every Converse response's `stopReason` is checked: `max_tokens` and `model_context_window_exceeded` reach the caller as a truncation flag or an error, and `tool_use` and guardrail stops are handled separately
- [ ] The server chooses `maxTokens`, and it is large enough for the real output
- [ ] (connect + read) × attempts × sequential calls < the API's integration timeout (29 s by default for REST APIs), and < the Lambda timeout
- [ ] Throttling maps to 429/503, model failures to 502, bad input to 400, and nothing returns an error with HTTP 200
- [ ] The model ID comes from config, and a missing value or placeholder gives a clear error, never a silent fallback
- [ ] The role allows exactly the models the code calls. For a cross-Region profile, that's the profile ARN plus the foundation model ARN in every destination Region
- [ ] Model invocation logging, if on, is encrypted, access-restricted and has retention, because it stores unmasked prompts

## Prompts and output
- [ ] Rules are in the system prompt, and user or retrieved text is tagged and escaped
- [ ] The model only receives data it may repeat
- [ ] There is an explicit "I don't know" path
- [ ] Generated SQL is read-only and row-capped, and runs as a read-only role
- [ ] Model text shown in a page is escaped
- [ ] Parsers fail closed (REVIEW or 502), and never show a default answer
- [ ] Sums, ordering, links and sources are produced by code
- [ ] `<thinking>` blocks are stripped from agent replies

## Guardrails
- [ ] The guardrail is actually passed (`guardrailConfig`) or called (ApplyGuardrail), not just created
- [ ] Production uses a numbered version, not DRAFT
- [ ] Each prompt is evaluated once: ApplyGuardrail or `guardrailConfig`, not both
- [ ] Only the newest turn (plus retrieved text placed in it) is in `guardContent`, tool output is screened with ApplyGuardrail, and blocked exchanges are dropped from history
- [ ] A masking-only intervention (ANONYMIZED) is treated as an answer, not a block
- [ ] Streaming with a guardrail uses `streamProcessingMode: "sync"` for sensitive content
- [ ] The trace is not logged
- [ ] A must-block list and a must-pass list are run after every change
- [ ] Updates were read-merge-write, then waited for READY, then versioned

## Retrieval
- [ ] The score floor was measured on this index, not copied from another store
- [ ] Below the floor, the code skips the model call
- [ ] Chunking was tested with real questions
- [ ] The loaded data is a random sample or the full set, not a sorted slice
- [ ] Negation is a filter (`must_not`), not left to the embedding
- [ ] Ingestion runs when documents change, and readiness is probed with Retrieve
- [ ] There are answerable and unanswerable test sets

## API and front end
- [ ] Every method except OPTIONS has an authorizer
- [ ] CORS names your origin and allows the `Authorization` header, and the Lambda returns CORS headers on errors and OPTIONS. Gateway 4XX and 5XX responses carry them too
- [ ] Stage or method throttling (or a usage plan) is set, and public REST APIs have WAF
- [ ] Logs hold metadata only, log groups have retention, and API Gateway data tracing is off
- [ ] Input size is capped before any model call
- [ ] CloudFront uses OAC, CDN scripts have SRI, and uploads are followed by an invalidation
- [ ] Secrets are in Secrets Manager, not env vars
- [ ] Every request parameter that changes the answer is a stage cache key, tested with two IDs inside one TTL
- [ ] Every non-OPTIONS method has an authorizer, and no open route sits in the same collection as a protected one (`apigw_rest_audit.py`)
- [ ] Handlers check that the caller owns the record (Cognito `sub` or IAM ARN), not just that a token exists
- [ ] Claims used for authorization can't be written by users (app client write attributes)
- [ ] REST APIs use TLS 1.2 or an enhanced `SecurityPolicy_*` policy, data tracing is off and access logs are on
- [ ] CloudFront folder behaviors use wildcards, and signed-content behaviors restrict viewer access with a key group (`cf_behavior_check.py`)
- [ ] Pre sign-up triggers never auto-verify self sign-ups (`presignup_allowlist.py`)

## Agents and tools (`agents-and-tools.md`)
- [ ] The caller's identity comes from the authorizer, not from the conversation
- [ ] User and session IDs are bound from the verified request, never taken from tool arguments the model fills
- [ ] Lookups are exact-match, not `LIKE '%name%'`
- [ ] Write tools are idempotent, with atomic stock or balance checks in the same statement
- [ ] Connections are reused and closed
- [ ] The tool loop has a call cap, and tool failures go back to the model as error results, not as empty success
- [ ] Each tool's schema matches what its handler reads (names and JSON types), and was tested with `tools/list` and `tools/call` events
- [ ] Refusals are tool errors (`isError: true`), not success text starting with "Rejected:"
- [ ] Each specialist agent has only its own tools; a gateway with many tools uses semantic search
- [ ] Runtime updates resend every setting, and tests wait for READY on the new version
- [ ] Callers that must not move with DEFAULT invoke a named endpoint pinned to a version
- [ ] No secrets in runtime env vars, because `get-agent-runtime` shows them
- [ ] Every gateway target points at the right ARN; a wrong one still shows Ready
- [ ] Credential providers exist before the targets that use them
- [ ] Peer agents are found by capability and version, retries sit behind a circuit breaker per agent, and nothing is dropped when retries run out
- [ ] Payloads between agents carry only the fields the next agent needs, checked by value
- [ ] Risky tools pause for human approval, and an unreadable model verdict goes to a person, never to a default decision

## Agent identity and policy (`agent-security-and-identity.md`)
- [ ] Every production runtime and gateway has inbound auth; a gateway with none accepts calls from anyone with its URL
- [ ] The user-ID token path (`GetWorkloadAccessTokenForUserId`) is closed with an explicit Deny once a JWT authorizer is in place
- [ ] JWT authorizers set audience, allowed clients, scopes and a custom claim that refuses ID tokens
- [ ] `Authorization` is in `requestHeaderAllowlist` wherever the agent must exchange the token
- [ ] Each hop exchanges its token (OBO) for one addressed to the next hop; no agent forwards the token it received
- [ ] Each exchange is checked: same `sub`, `aud` equal to the next hop only, no scope wider than asked
- [ ] A replayed login token is refused at the downstream agent (tested)
- [ ] A hand-written JWT check pins the algorithm, verifies the signature before reading claims, and denies on a missing `exp`, wrong `iss` or `aud`, or an ID token
- [ ] Cedar permits for safe tools exist before the gateway is switched to ENFORCE
- [ ] Policies that read tags or fields guard them with `hasTag` or `has`, and `like` patterns match delimiters
- [ ] A rule on a caller-declared field is backed by a lookup in the tool or an interceptor
- [ ] Every policy reached ACTIVE; `statusReasons` were read for any CREATE_FAILED
- [ ] Free-text tool arguments pass a prompt-attack check (a guardrail condition or ApplyGuardrail)
- [ ] ApplyGuardrail masks PII on payloads crossing agent boundaries, and tokens don't carry identity claims the next hop doesn't need
- [ ] Workload token calls are logged with CloudTrail data event selectors, and token fetch failures have an alarm
- [ ] The audit write fails closed: if it fails, the hop doesn't proceed

## Memory and shared state (`agents-and-tools.md`, `data-for-agents.md`)
- [ ] State that must survive a session stop lives in Memory or a database, not in the runtime process
- [ ] Memory strategy namespaces match exactly what the agent reads and writes, and start and end with `/`
- [ ] Memory was tested by stating a fact, waiting for extraction, then asking in a new session
- [ ] Turn IDs are claimed with a create-only write; history is read oldest first and paged past 1 MB
- [ ] Shared state uses conditional, versioned writes and consistent reads, and a lost race reloads instead of overwriting
- [ ] State is encoded through its types (enums stay enums) with a schema version, and was tested across processes
- [ ] Input is checked by a guardrail before it is written to long-term memory

## Evaluation and observability (`agent-evals-and-observability.md`)
- [ ] The eval set scores correctness against ground truth, not only reference-free style judges
- [ ] Every custom judge's scale was read and tried on a known wrong answer
- [ ] Dimensions you aren't tuning stay in the same batch, so a gain on one doesn't hide a loss on another
- [ ] The set has refusal cases, is large enough for the bar (10 of 10 can't show 0.80), and counts errored sessions as failures
- [ ] Each run uses one prompt version, recorded before and after
- [ ] The judge comes from a different model family than the agent
- [ ] Only one tracer provider exists, and logs are written inside the span so they carry the trace ID
- [ ] Thread-pool work copies the trace context
- [ ] Telemetry writes can't fail the request, and dropped writes are counted
- [ ] Raw user queries and PHI are not in span attributes or logs; subjects are keyed hashes
- [ ] `X-Amzn-Trace-Id` from untrusted callers is stripped
- [ ] Cost and token totals come from an unsampled ledger or `AWS/Bedrock` metrics, with the cache read and write split
- [ ] Cached prompt prefixes are byte-identical across calls
- [ ] Alarms are on rates with a minimum-traffic guard, and count filters default to 0

## Data stores for agents (`data-for-agents.md`)
- [ ] Each agent role has its own IAM role scoped to its own store, proved with the policy simulator
- [ ] Database tools run as the same read-only user the agent uses, not admin
- [ ] Lambda reaches Aurora through the Data API with a secret ARN per privilege level, never a password env var
- [ ] pgvector distance operators match the index operator class
- [ ] Generated Cypher passes `scripts/cypher_guard.py` and runs as a read-only identity
- [ ] Neo4j MERGE keys have uniqueness constraints before seeding
- [ ] Governed metrics come from an allow-list of parameterised SQL, not from SQL the model writes
- [ ] Athena workgroups set a per-query scan limit
- [ ] Lake Formation data cell filters list allowed columns only and have a SELECT grant
- [ ] Ingest jobs read only their own date's prefix and upsert, so reruns don't duplicate rows
- [ ] Hand-added items match the types and sentinels the code reads (`ddb_item_check.py`), and money writes are conditional and transactional

## AI services (`ai-services.md`)
- [ ] Each moderator's failure counts as "not checked", never as "clean", and the combined decision fails closed
- [ ] Text is split by UTF-8 bytes to each service's limit before the call
- [ ] Comprehend thresholds were tuned per label on labelled samples
- [ ] PII handling is decided (block, redact or allow), and responses carry PII types without values
- [ ] Exit codes for moderation can't be faked by a crash (0 ALLOW, 10 BLOCK, 11 REVIEW)
- [ ] Async job names are derived from the input (key and ETag), so a repeated event can't start a second job
- [ ] Transcripts and extracted text are treated as untrusted input to the model
- [ ] Service roles passed to Textract, Personalize and Transcribe are scoped, and service-principal trust uses `aws:SourceArn` and `aws:SourceAccount`
- [ ] Moderation and AI service endpoints have authentication
- [ ] Every Lex intent that reads or changes an account has the authentication context as an input context
- [ ] Sensitive Lex slots set obfuscation explicitly, and the fulfilment Lambda doesn't log the event or rows read back
- [ ] Auth state and attempt counters live server-side, not in session attributes
- [ ] Users reach a numbered bot version through its own alias, not the TestBotAlias
- [ ] Textract parsing keeps every ExpenseDocument, every selected checkbox, items without a price, and an empty (not '0') missing total
- [ ] Field confidence is the minimum over the KEY/VALUE pair and its words, and low-confidence fields go to a review queue
- [ ] Recommendations score unseen items and are judged on ranking metrics against a test set with negatives
- [ ] Recommendation write-back uses UpdateItem, and customers with no picks get an empty list
- [ ] Sentiment input is the plain transcript, split under 5 KB, scored per turn or with Call Analytics

## Data platform (`data-platform.md`)
- [ ] DMS mappings name business schemas and exclude system schemas (`dms_lake_config.py lint` passes)
- [ ] Queries over DMS CDC output use a current-state view or Iceberg MERGE, not raw `COUNT(*)`
- [ ] DMS endpoints read Secrets Manager and use SSL require or verify-full, and the replication instance isn't public
- [ ] IAMAllowedPrincipals holds nothing on governed resources, and the location is registered in Lake Formation mode
- [ ] Sensitive tables use include-list column grants, and every grant option is intended (`lf_permission_plan.py audit`)
- [ ] Spark overwrites of partitioned paths use dynamic partition overwrite, and each catalog table has one owner
- [ ] New partitions are registered with projection, a scheduled crawl or DDL, not a crawl per file
- [ ] Materialized views over lake or federated tables have a scheduled refresh and their own grants
- [ ] Federated MySQL schemas use the reader endpoint and a read-only database user with its own secret
- [ ] Cache-aside: a hit skips the database (GET against SET counts), keys hash the SQL plus typed parameters, and writes delete keys
- [ ] Money stays decimal in Glue, DynamoDB and the cache
- [ ] QuickSight row-level security is tested as a reader who doesn't own the dataset

## Streaming (`data-for-agents.md`)
- [ ] Firehose transforms return one record per input with base64 data, and undated records fail instead of landing in a junk partition
- [ ] Stream event source mappings use bisect on error, a retry limit, a maximum record age and an on-failure destination
- [ ] `ReportBatchItemFailures` is turned on wherever the handler returns partial failures
- [ ] Glue column types match the JSON values the stream sends
- [ ] MSK replication factor is at most the broker count, min ISR is at most RF minus 1, and auto-create is off (`msk_config_lint.py` passes)
- [ ] Kafka producers use acks=all with idempotence and check each send; consumers commit after an idempotent write
- [ ] Firehose producers resend the entries that came back with an ErrorCode, and a nonzero FailedPutCount is never ignored
- [ ] MSK clients use IAM over TLS, and admin UIs aren't public
- [ ] A stream scorer makes one model call per batch, writes keyed on the event ID, bounds retries and sizes its timeout to the batch

## Network and IAM
- [ ] A private function has an endpoint (or a route) for every service it calls
- [ ] Interface endpoint security groups allow 443, and private DNS is on
- [ ] Endpoint policies are scoped, and were checked separately from the IAM simulator
- [ ] `aws:SourceVpce` restrictions are Deny statements with an admin exemption
- [ ] No wildcard actions on `*` resources in function roles
- [ ] A Lex fulfilment Lambda's resource policy is scoped to the bot alias ARN, and guest Cognito identities can't call production bots
- [ ] ECS task definitions take database passwords from `secrets`, not environment variables
- [ ] Glue JDBC connections reference a Secrets Manager secret, and the read permission is scoped to that secret
- [ ] Redis requires transit encryption and has AUTH or RBAC
- [ ] Transit Gateway: every subnet route table routes to the other VPCs' CIDRs, attachments exist in each AZ, and CIDRs don't overlap (`tgw_route_plan.py`)
- [ ] VPC Lattice targets allow the target and health-check ports from the Lattice prefix list, and an ALB behind CloudFront allows only the CloudFront origin-facing list
- [ ] The ALB access-log bucket uses SSE-S3 and the log delivery service principal, with the account ID in the resource path

## Async work and pipelines
- [ ] Every wait checks a real readiness condition and has a timeout and a failure exit
- [ ] Step Functions loops have `TimeoutSeconds`, Choices have a Default, and CreateEndpoint is followed by a DescribeEndpoint poll (`scripts/asl_lint.py` checks for a later Wait state)
- [ ] Poll loops repeat only on "still working" states and exit on everything else
- [ ] After a nested `ResultPath`, later states read the nested path
- [ ] Training runs as a training job, with per-epoch evaluation and early stopping
- [ ] Endpoint waits have a deadline, and OutOfService or Failed ends the wait
- [ ] A Lambda in front of a SageMaker endpoint caps input, keeps timeouts under the API limit, and maps errors to status codes
- [ ] Queue consumers ack the `s3:TestEvent` message, derive record IDs from key and version, and look the ID up before paying for OCR
- [ ] Batch OCR records a per-image error and tracks the keys it processed
- [ ] Hyperparameters are checked against the training script's ranges, channels point at processed prefixes, and artifacts live outside the data lake (`sagemaker_preflight.py`)
- [ ] Model versions are approved from an evaluation step, not by hand
- [ ] SQS handlers loop over all records and return `batchItemFailures`, queues have DLQs, and topics have subscriptions (`sam_lint.py`)
- [ ] API Gateway to SQS templates urlEncode the body and map 4xx and 5xx, and Step Functions tasks have Catch
- [ ] S3 notification changes read, merge and write; rules are prefix-scoped; outputs can't retrigger the function (`s3_event_wiring.py`)
- [ ] Code and the state machine read one shared threshold, not two copies

## ML endpoints (`training-and-pipelines.md`)
- [ ] TGI containers: SM_NUM_GPUS equals the instance's GPUs, MAX_TOTAL_TOKENS is above the input limit, and HF_MODEL_ID is set (`sagemaker_preflight.py model`)
- [ ] Custom images: the repository lets sagemaker.amazonaws.com pull, the tag is known to be good, and workers are at least 1
- [ ] GPU endpoints have InstancePools or a planned fallback, and a startup timeout sized to the model
- [ ] Data capture is on, the scaling target comes from a load test in invocations per minute, and each variant has one policy
- [ ] After each endpoint update, the config name, each variant's model and data capture are read back

## Containers and resilience (`containers-and-compute.md`, `resilience-and-operations.md`)
- [ ] Images deploy by digest or pinned tag; serving pods have requests, a readiness probe and at least 2 replicas (`k8s_manifest_lint.py`)
- [ ] Each service has its own Ingress in one `group.name`, and no Ingress object is defined in two files
- [ ] Each pod or task has its own role (Pod Identity or IRSA; a task role separate from the execution role), and secrets come from `secrets` (`ecs_taskdef.py lint`)
- [ ] Money moves in conditional updates or TransactWriteItems with a ClientRequestToken, and balances aren't read from the DAX cache
- [ ] Map MaxConcurrency times job time fits TimeoutSeconds, and the item list fits 256 KiB or uses a Distributed Map (`sfn_batch_fanout_check.py`)
- [ ] The Auto Scaling group spans 2 or more AZs with ELB health checks and a minimum of 2, and Aurora has a replica in another AZ (`resilience_audit.py`)
- [ ] Backups: S3 versioned, every required ARN selected, a UTC schedule, a short start window, Vault Lock, a cross-account copy and restore tests
- [ ] Vault copies are checksum-verified before any source object is deleted

## Security and compliance (`security-and-compliance.md`, `financial-services.md`)
- [ ] `kms:Sign` is scoped to the key ARN with `kms:SigningAlgorithm` pinned; the verifier holds the old and new public keys during a rotation, and retired keys are removed (`kms_sign_verify.py`)
- [ ] Signed messages carry the key ID, issue time and a nonce; repeats are rejected, and a failed verification returns 401 or 403
- [ ] Every WAF body, JSON body, cookie and header statement uses OversizeHandling MATCH, or a blocking size rule runs first (`waf_acl.py audit`)
- [ ] No Allow rule runs before the XSS and SQLi rules, and label rules come after the managed group that adds the label
- [ ] The origin accepts only CloudFront (prefix list, secret header or VPC origin), and the default execute-api endpoint is off behind a custom domain
- [ ] WAF logging is on with redacted fields, and login and API paths have a rate-based rule
- [ ] The Glue security configuration encrypts S3, CloudWatch Logs and job bookmarks, and connections use a Secrets Manager secret and require SSL
- [ ] Masked output passes `pii_scan.py scan --mode masked` before release
- [ ] The records bucket has Object Lock in compliance mode, a retention minimum and maximum and noncurrent-version expiry, and landing-bucket expiry covers processed data only (`lifecycle_audit.py`)
- [ ] A trail keeps KMS read events, with log file validation on

## Evaluation and cost
- [ ] Claimed improvements are larger than their noise, and say which way the metric moved
- [ ] Reward and classifier labels are read by name
- [ ] Hourly resources (recommenders, notebooks, endpoints) have an owner and a stop plan
- [ ] Forecasts are reported next to the naive forecast and MASE, built from t-1 features with a train-only scaler (`forecast_eval.py`)
- [ ] Classifier thresholds come from precision and recall at the business cost, not from accuracy
- [ ] API caches, endpoints with a minimum of 2 instances and endpoints left after notebooks each have an owner and a delete date
