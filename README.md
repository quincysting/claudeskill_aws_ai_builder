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

## What's inside

- `SKILL.md`: ten rules, the build and review workflows, a debug-by-symptom table, and where to find each script and reference
- `references/`: 19 files: 16 topic references, the review checklist, the scripts index and a guide to restricted or short-lived accounts
- `scripts/`: 39 Python checks and helpers, each with its tests and sample inputs under `scripts/fixtures/`
- `docs/`: the overview diagram (`overview.html` is the editable source, `overview.png` the export)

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
