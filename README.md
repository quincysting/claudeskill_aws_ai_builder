# aws-ai-builder

A Claude Code skill for building, reviewing and debugging AI workloads on AWS and the platform they run on. It covers:

- Bedrock: Converse, Guardrails and Knowledge Bases
- agents: AgentCore (Runtime, Gateway, Memory, Identity, Policy and Evaluations), Bedrock Agents, Strands and MCP
- AI services: Textract, Comprehend, Transcribe, Lex, Personalize, Translate and Rekognition
- SageMaker: training jobs, fine-tuning, the model registry, endpoints, custom containers and batch transform
- serverless front ends: API Gateway, Lambda, SAM, Step Functions, CloudFront and Cognito
- security and compliance: KMS signing, WAF, PII discovery and masking, log processing and record retention
- the data platform: data lakes, Lake Formation, DMS, Kinesis, Firehose, MSK, Redshift and QuickSight
- containers and compute: EKS, ECS and Batch
- networking: private VPCs, endpoints, Transit Gateway and VPC Lattice
- resilience: backups, isolated vaults, resilience checks and incident response
- regulated financial-services builds, mapped to the controls above

The rules come from hands-on builds where the checks passed but the system was still broken, so they focus on what goes wrong in practice.

![How the skill works](docs/overview.png)

## Install

```bash
git clone https://github.com/quincysting/claudeskill_aws_ai_builder ~/.claude/skills/aws-ai-builder
```

Claude Code loads the skill when a task matches the description in `SKILL.md`, or when you ask for it by name.

## Codebase at a glance

```
aws-ai-builder/
|-- SKILL.md                        Claude reads this first: 10 rules, build and review
|                                   workflows, a debug-by-symptom table, and where each
|                                   script and reference lives
|-- references/                     loaded only when a task needs them (19 files)
|   |-- models-and-prompts.md             |-- serverless-apps.md
|   |-- guardrails.md                     |-- network-and-iam.md
|   |-- rag-and-vectors.md                |-- security-and-compliance.md
|   |-- agents-and-tools.md               |-- data-for-agents.md
|   |-- agent-security-and-identity.md    |-- data-platform.md
|   |-- agent-evals-and-observability.md  |-- containers-and-compute.md
|   |-- ai-services.md                    |-- resilience-and-operations.md
|   |-- training-and-pipelines.md         |-- financial-services.md
|   |-- review-checklist.md         204 checks in 19 sections
|   |-- scripts.md                  what each script does and was tested against
|   `-- sandbox-accounts.md         working in a restricted or short-lived account
|-- scripts/                        39 Python audits and helpers, one tool per file
|   |-- <tool>.py                   standard library first; boto3 only when it calls AWS
|   |-- test_<tool>.py              unit, CLI end-to-end and moto tests
|   |-- test_e2e_original_*.py      end-to-end tests for the first 14 scripts
|   |-- test_skill_integrity.py     checks the skill itself: listings, CLIs, no IDs
|   `-- fixtures/<tool>/            sample inputs the end-to-end tests run on
|-- docs/                           overview diagram: overview.html (source) and .png
|-- LICENSE                         MIT
`-- README.md
```

How a task moves through it:

```
  your task --> SKILL.md --+--> references/<topic>.md --> rules, snippets, doc sources
  (build,       (rules,    |
   review,       router)   +--> scripts/<tool>.py --------> exit 0  checks pass
   debug)                  |      (audit a config,          exit 1  findings
                           |       export or template)      exit 2  bad input or AWS error
                           |
                           +--> references/review-checklist.md --> review report
```

Scripts by domain:

```
models and agents   kb_rag  rrf_fusion  guardrail_checks  summarize_api  dynamodb_state
                    cypher_guard  jwt_authorizer  obo_exchange  policy_smoke_test
                    genai_telemetry  create_custom_evaluator
AI services and ML  lex_bot_audit  textract_expense_rows  textract_form_consumer
                    reco_data_audit  forecast_eval  sagemaker_preflight
APIs and front end  apigw_rest_audit  sam_lint  cf_behavior_check  s3_event_wiring
                    presignup_allowlist  ddb_item_check  asl_lint
security            kms_sign_verify  waf_acl  lifecycle_audit  pii_scan
data platform       lf_permission_plan  msk_config_lint  dms_lake_config
                    firehose_ingest  firehose_transform
containers and ops  k8s_manifest_lint  ecs_taskdef  sfn_batch_fanout_check
                    resilience_audit
networking          tgw_route_plan  secure_sm_catalog
```

Each script prints its usage with `python scripts/<tool>.py --help`, except five libraries and Lambda handlers (`dynamodb_state`, `firehose_transform`, `genai_telemetry`, `jwt_authorizer`, `obo_exchange`) that you import or deploy.

## Tests

```bash
cd ~/.claude/skills/aws-ai-builder
python -m pytest scripts
```

- You need Python 3.10 or later and pytest.
- The tests make no calls to AWS. They run at three levels:
  - unit tests with fake AWS clients;
  - end-to-end tests that run each script's command line on sample inputs and check the exit code and output;
  - AWS calls run against moto's local emulation, for the services moto supports.
- `test_skill_integrity.py` checks the skill itself: every script is documented and tested, every reference is listed, every CLI starts, and the docs hold no account IDs or local paths. To also check for terms you keep private, list them in a git-ignored `.private-terms` file (see the test's docstring).
- Some tests use botocore, PyJWT, cryptography, moto, numpy, pandas, PyYAML, opentelemetry-sdk or mcp when they're installed, and skip without them.
- On 2026-11-29 there were 1,194 tests: 1,193 passed and 1 was skipped, because the installed botocore predates managed knowledge bases.

## How far it's checked

- The facts in the references were checked against the AWS docs. Where the docs don't confirm something seen in practice, the text says "observed in testing".
- Every script is tested against fakes and through its command line. Where moto supports the service, the AWS calls also run against moto.
- Bedrock runtime and AgentCore calls have no moto emulation, so those paths are tested with fakes only.
- `kb_rag.py` and `asl_lint.py` were also run against real AWS resources. The other scripts' AWS calls haven't been run against a real account, so try them on a test account first.

## License

MIT. See `LICENSE`.
