# Training, serving and pipelines on SageMaker

Contents: PEFT and LoRA, instruction fine-tuning a causal LLM, training that stops in time, rewards and classifiers, judging a result, forecasts, processing and training jobs, model registry, endpoints that start, LLM containers on TGI, custom inference containers, variants, data capture and auto scaling, batch transform, serving a LoRA adapter, invoking the endpoint from Lambda, scoring behind an API, scoring on a stream, Step Functions for ML, CI/CD, cost, doc sources. Rules come from the docs listed at the end unless they say "observed in testing" or quote measured figures. The API stage cache is in `serverless-apps.md`, private subnets and endpoint policies in `network-and-iam.md`, and stream trigger settings in `data-for-agents.md`.

## PEFT and LoRA

```python
from peft import PeftModel
from transformers import AutoModelForSeq2SeqLM

base = AutoModelForSeq2SeqLM.from_pretrained("google/flan-t5-base")
policy = PeftModel.from_pretrained(base, "./adapter-dir/", is_trainable=True)  # default False loads it frozen
```

- Ship the adapter, not a copy of the model: a FLAN-T5-base adapter was 14 MB against a 990 MB base, with 1.41% of parameters trainable. `PeftModel.from_pretrained` has no `lora_config` parameter (it is `config`), so passing `lora_config=` changes nothing and the saved `adapter_config.json` decides the setup.
- Pin trl, transformers and peft together, and keep the serving container's library versions close to the training ones.

| Measured run | Base | LoRA | Trainable | Artifact |
|---|---|---|---|---|
| Summarizer | FLAN-T5-base | r 32 on `q` and `v` | 3.54M of 251M (1.41%) | 14 MB adapter |
| Instruction model | Pythia-2.8B in 8-bit | r 256, alpha 512 | 83.9M of 2.86B (2.93%) | 785 MB `lora_model.tar.gz` |
| Instruction model | Dolly-v2-3B in 8-bit | r 256, alpha 512 | 83.9M of 2.86B (2.93%) | about 311 MB: adapter plus serving code |

## Instruction fine-tuning a causal LLM

Wrap each `instruction`, `response` row in one fixed template, make its markers special tokens, and compute the loss on the answer only:

```python
import numpy as np
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, DataCollatorForLanguageModeling

INSTRUCTION, RESPONSE, END = "### Instruction:", "### Response:\n", "### End"
INTRO = "Below is an instruction that describes a task. Write a response that appropriately completes the request."
PROMPT = f"{INTRO}\n{INSTRUCTION}\n{{instruction}}\n{RESPONSE}{{response}}\n{END}"

tok = AutoTokenizer.from_pretrained(BASE, padding_side="left")
tok.pad_token = tok.eos_token
tok.add_special_tokens({"additional_special_tokens": [END, INSTRUCTION, RESPONSE]})   # one id each
model = AutoModelForCausalLM.from_pretrained(BASE, device_map="auto",
                                             quantization_config=BitsAndBytesConfig(load_in_8bit=True))
model.resize_token_embeddings(len(tok))
model = prepare_model_for_kbit_training(model)   # older peft had prepare_model_for_int8_training, removed in 0.10.0
model = get_peft_model(model, LoraConfig(r=256, lora_alpha=512, lora_dropout=0.05, task_type="CAUSAL_LM"))

class CompletionOnly(DataCollatorForLanguageModeling):   # use with mlm=False
    def torch_call(self, examples):
        batch = super().torch_call(examples)
        marker = self.tokenizer.convert_tokens_to_ids(RESPONSE)
        for i in range(len(examples)):
            hits = np.where(batch["labels"][i] == marker)[0]
            if len(hits) == 0:
                raise RuntimeError("response marker missing; was it added as a special token?")
            batch["labels"][i, : hits[0] + 1] = -100    # no loss on the prompt
        return batch
```

- The special tokens do two jobs: the collator finds the answer's start by one token id, and inference stops at `### End` and slices out the answer. Raise on an empty instruction or response, so a blank answer never becomes training data.
- Tokenize with `max_length=256` and drop rows that would be cut. In one 154-pair dataset, 147 fit, split 133 for training and 14 for evaluation.
- Measured: the 8-bit 3B base took about 3 GB on a 16 GB T4, and training used about 5.9 GB at 75 to 85% GPU for 8 to 10 minutes. 1,330 steps of the 2.8B model took 5 min 50 s on an ml.g5.4xlarge, at batch size 1 because the notebook defined a batch of 64 with gradient accumulation and passed neither to the trainer.
- Shut down earlier kernels before you load the model, or the 8-bit load and training run out of GPU memory. Check with `nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv`.
- Run long notebooks headless, one cell at a time as in the UI, so a browser hiccup can't stop them: `nohup jupyter nbconvert --to notebook --execute --ExecutePreprocessor.kernel_name=conda_pytorch --ExecutePreprocessor.timeout=-1 train.ipynb --output train.executed.ipynb &`. Pass the kernel name: a notebook's metadata can name `conda_pytorch_p310` while the registered kernel is `conda_pytorch` (`jupyter kernelspec list`). `onnxruntime ... GPU device discovery failed` and `FutureWarning`s were harmless.

## Training that stops in time

Small data overfits fast. Pythia-2.8B with LoRA rank 256 on 133 rows took validation loss from 2.096 to 3.555, and only the last weights were saved. Evaluate every epoch and keep the best:

```python
from transformers import EarlyStoppingCallback, Trainer, TrainingArguments

args = TrainingArguments(output_dir="out", per_device_train_batch_size=8, num_train_epochs=10,
                         eval_strategy="epoch", save_strategy="epoch", save_total_limit=2,
                         load_best_model_at_end=True, metric_for_best_model="eval_loss")
trainer = Trainer(model=model, args=args, train_dataset=train, eval_dataset=val,
                  callbacks=[EarlyStoppingCallback(early_stopping_patience=2)])
```

Older transformers releases call it `evaluation_strategy`.

| Measured run | Training loss | Validation loss | Best point |
|---|---|---|---|
| 133 rows, 10 epochs | 2.166 to 0.007 | 2.096 at step 100, 3.555 at step 1,330 | Step 100; `save_steps=20000` kept no checkpoint |
| 58 rows | about 2.1 to 0.005 | about 2.1 to 3.5 | The first evaluation |
| 10 epochs, evaluated every 100 steps | 2.145 to 0.025 | 2.238 at step 100, 3.572 at step 500 | Step 100 |

All three have the same shape: validation loss is lowest at the first evaluation and climbs while training loss falls. Read both curves before you package anything. Rank 256 is the rank that overfit here; try a lower rank, more dropout or fewer epochs.

## Rewards and classifiers

Read labels by name. A text-classification pipeline returns labels sorted by score, so position 0 changes from text to text, and a reward that reads `[0]` rewards toxic text.

```python
raw = clf(texts, top_k=None, function_to_apply="none")   # raw logits for every label

def label_score(scores: list[dict], label: str = "nothate") -> float:
    return next(float(s["score"]) for s in scores if s["label"] == label)
```

- Use raw logits as the PPO reward, and softmax probabilities only for reading. A compliment scored 4.65 on `nothate` and -4.18 on `hate` (P(hate) 0.00015); an insult scored -2.06 and 1.67 (P(hate) 0.977).
- A PPO run of 10 steps of 16 prompts took about 62 s a step on CPU. Mean returns were negative although scores were about +2, most likely because trl folds a per-token KL penalty into the reward. Ten steps is a demo, not training. That loop relies on trl 0.8's `step(queries, responses, scores)`, so keep `trl==0.8.0`, `transformers==4.47.0` and `peft==0.14.0` together.

## Judging a result

- Compare a change with its noise: a 0.0136 gain inside a standard error of about 0.029 is no gain.
- Use a fixed evaluation set, several samples per prompt, and say which way the metric moved. A reported "+37.6% improvement" that was an increase in toxicity should read "37.59% higher (worse)".
- Read the best and worst examples. The top gain in one evaluation was a hallucinated summary.
- Check cheap ratios first. A length ratio of 7.98 makes BLEU meaningless.
- Cosine similarity of answers measures topic overlap, not correctness.
- 100 samples per group give a hint, not a finding. Personalize's minimum data proves the pipeline runs, not that the model is good.
- Read the evaluation loop too. A loop that broke on `i > num_samples` scored 11 prompts for "10 samples", and a `GenerationConfig` with `top_k` misspelt as `tok_k` decoded with the default.
- At a 0.17% fraud rate, "never fraud" scores 99.8% accuracy. Linear learner with `binary_classifier_model_selection_criteria="precision_at_target_recall"` and `target_recall=0.9` keeps the model with the best precision at that recall. One such model reached recall 0.903 at precision 0.108, about 9 false alerts per fraud: fine for a review queue, too many for declines.

## Forecasts

A one-step forecast has to beat "tomorrow = today" before its RMSE means anything. On one 90-day test, naive persistence scored RMSE 0.892, an LSTM 1.468, and a Random Forest 0.618 with two leaking features but 1.189 once they were fixed.

- Split by time and fit scalers on the training slice only. A scaler fit on the whole series lets the test range shape the training inputs.
- A feature for day t may use values up to t-1. `diff()` and `rolling(14).mean()` include the value being predicted; shifted by one day, the "winner" above lost to naive.
- Report the naive forecast and MASE (MAE over the in-sample naive MAE; below 1 beats naive) with every RMSE.
- Training loss isn't forecast quality. Batch 25 with 15 epochs ran 40% faster than batch 32 with 25 epochs, and the final loss barely moved (0.0045 against 0.0043).
- `scripts/forecast_eval.py` exits 1 when the model doesn't beat naive on RMSE, and `leaky_features(fn, y)` names the columns of a feature function that use y[t] or later:

```
python scripts/forecast_eval.py prices.csv --col close --test 90 --pred preds.csv --pred-col predicted
```

The same gate in SQL over a published predictions table; on the example above it gave 1.473 for the model against 0.895 for naive:

```sql
WITH p AS (SELECT ticker, real_price, predicted_price,
                  lag(real_price) OVER (PARTITION BY ticker ORDER BY date) AS prev_price FROM predictions)
SELECT ticker, sqrt(avg(power(real_price - predicted_price, 2))) AS rmse_model,
       sqrt(avg(power(real_price - prev_price, 2))) AS rmse_naive
FROM p WHERE prev_price IS NOT NULL GROUP BY ticker;
```

## Processing and training jobs

- A processing job's inputs and outputs live under `/opt/ml/processing/`. The script can be an input of its own: send it as channel `code` to `/opt/ml/processing/input/code`, set the entrypoint to `python3` with the script's absolute path as the argument, and send the data to `/opt/ml/processing/input`. Nested paths like these were accepted in testing.
- Read a failed training job's failure reason first: it shows the command that ran, such as `train.py --epochs 0 --learning_rate 10.0`. Check that the channels point at the processed `train/` and `validation/` prefixes, not `raw/`. Clone the job, fix it, and give it a new name, since names are unique per account and Region. `scripts/sagemaker_preflight.py hyperparameters job.json --range "epochs=[1,100]" --range "learning_rate=(0,0.1]"` checks the values first.
- Hyperparameters are strings in the API (100 at most) and reach a script-mode `train.py` as command-line flags. Channel `NAME` arrives at `/opt/ml/input/data/NAME` (`SM_CHANNEL_NAME`, up to 20 channels), and what the script writes to `SM_MODEL_DIR` (`/opt/ml/model`) is the artifact hosting deploys. TF Serving loads only numbered version folders, so save to `SM_MODEL_DIR/00000000/` or `SM_MODEL_DIR/1/`.
- With network isolation the container makes no network calls, so pip can't run there. Vendor dependencies into `source_dir`, for example as wheels in `source_dir/lib`.
- Parse structured hyperparameters with `ast.literal_eval` or typed flags, never `eval()`.
- Keep code and artifacts out of the data lake. `Session(default_bucket=<data lake>)` puts `sourcedir.tar.gz` and model artifacts next to governed data.
- SageMaker Python SDK v3 drops `Estimator`, `Model`, `Predictor` and their framework subclasses for `ModelTrainer` and `ModelBuilder`, and doesn't support MXNet. In testing, a v2 notebook on an image with v3 failed at `sagemaker.Session()` with AttributeError. For v2 code, run `%pip install "sagemaker<3"` and restart the kernel before you import it. Quote the spec: unquoted, `<3` is a shell redirect from a file named `3`, so the command fails and nothing installs.
- Object arrays are pickled, and NumPy 2 pickles fail to load on NumPy 1.25 or earlier, which older framework containers ship; in testing the error named `numpy._core`. Save plain numeric arrays (int64, float32), which `np.save` writes without pickling.

## Model registry

- A version registered as `PendingManualApproval` is approved with `update_model_package(ModelPackageArn=arn, ModelApprovalStatus="Approved")`. With the SageMaker project templates, that change starts the CI/CD deploy.
- In testing, the console couldn't edit a model package's inference specification and Studio could. Studio shows the container URI on the version's Deploy card, so check the image tag before you approve.
- Approve from an evaluation: a pipeline condition step can gate it, and `forecast_eval.py`'s exit code is one such check.

## Endpoints that start

- An endpoint config can't change in place: create a new one and call UpdateEndpoint. A fix to a model's environment also means a new model, then a new config.
- A `Failed` endpoint accepts only DeleteEndpoint. Read `FailureReason` (the console's Errors tab), delete it, and recreate it under the same name; deleting took 1 to 10 minutes in testing.
- GPU capacity failures are slow: `InsufficientInstanceCapacity` showed as Failed only after about 30 minutes in testing. A production variant's `InstancePools` lists up to 5 instance types by priority, SageMaker moves to the next pool on a capacity error, and `VariantInstanceProvisionTimeoutInSeconds` (300 to 3600) bounds the wait. The console form didn't offer pools in testing, so set them through the API.
- If an LLM endpoint has no `/aws/sagemaker/Endpoints/<name>` log group after about 10 minutes, assume it is waiting for capacity, and have a fallback ready: a larger size of the same family keeps the GPU type, so `SM_NUM_GPUS` can stay. A role that allows only some instance types narrows the choice, so check it first.
- Match the serving image to the instance: a GPU image on a CPU instance type failed at startup in testing.
- Give a large model time to load with `ContainerStartupHealthCheckTimeoutInSeconds` (60 to 3600); 900 s was enough for a 7B model in testing.
- In testing, the new console Create endpoint page defaulted to inference components, which call `CreateInferenceComponent`; pick single model when the role may only call CreateEndpoint. The model page's Deploy button and the endpoint page's Add model also called APIs outside such a role.
- In testing, "Apply to endpoint" from the config list built a new config from the live endpoint: old model, no data capture, and the chosen clone ignored. Change the config from the endpoint's Settings (Change configuration, Use an existing endpoint configuration), then re-read the config name, each variant's model and data capture.

## LLM containers on TGI

```json
{"HF_MODEL_ID": "mistralai/Mistral-7B-Instruct-v0.1", "SM_NUM_GPUS": "1",
 "MAX_INPUT_LENGTH": "2048", "MAX_TOTAL_TOKENS": "4096"}
```

- The TGI SageMaker entrypoint exits unless `HF_MODEL_ID` is set, and passes `SM_NUM_GPUS` on as the shard count. Set it to the instance type's GPU count.
- `MAX_TOTAL_TOKENS` is the prompt plus the generated tokens, so it must exceed `MAX_INPUT_LENGTH`, the legacy name of `MAX_INPUT_TOKENS`. Set only one of the two: the current TGI launcher refuses to start when both are set. A model with `SM_NUM_GPUS=0` and a total of 1024 against an input of 2048 didn't start in testing.
- `scripts/sagemaker_preflight.py model model.json --gpus 1` checks these, worker counts and empty values (and the image tag with `--expect-tag`) before you wait out a deploy.
- The request is `{"inputs": prompt, "parameters": {"max_new_tokens": 256, "temperature": 0.7}}`. A Lambda in front of it can read `ENDPOINT_NAME`, `CONTENT_TYPE`, `MAX_TOKENS` and `TEMPERATURE` from its environment, so a model swap needs no code change.

## Custom inference containers

```json
{"Version": "2012-10-17", "Statement": [{"Sid": "AllowSageMakerPull", "Effect": "Allow",
  "Principal": {"Service": "sagemaker.amazonaws.com"},
  "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]}]}
```

- The SageMaker docs give this repository policy statement for inference pipelines; in testing, an endpoint whose image repository had no policy didn't start until it was added. `sagemaker_preflight.py ecr-policy` checks a policy for it, and flags any Deny that could match the pull, such as an endpoint-only Deny from `network-and-iam.md`.
- Deploy the tag that built cleanly. In testing, a model that pointed at a broken `:v1.0-beta` build failed and `:v1.0-stable` worked.
- A worker count of 0 (`MODEL_SERVER_WORKERS=0`) leaves nothing to serve requests.
- The request body is a contract. A container that splits a `text/csv` body on newlines and reads columns by position needs every field quoted and line breaks in free text replaced. One `transform_fn(model, data, content_type, accept)` can replace `input_fn`, `predict_fn` and `output_fn` in the framework containers.
- InvokeEndpoint takes a body of at most 6 MB (6,291,456 bytes), and one-hot or dense rows grow fast: 100 rows of 10,000 values as CSV already exceed it. Send larger inputs to asynchronous inference (1 GB) or batch transform.
- Check the output against the label set (AAA to CCC for a credit rating) before you store or return it.

## Variants, data capture and auto scaling

- Variant weights are relative: each variant gets its weight over the sum of all weights, so 0.9 and 0.1 split traffic 90/10. `UpdateEndpointWeightsAndCapacities` changes weights and counts without a new config. Weights are stored as floats, so 0.9 can read back as about 0.89999998.
- Data capture is part of the endpoint config: `EnableCapture`, `InitialSamplingPercentage` (0 to 100), `CaptureOptions` (Input, Output or both), `DestinationS3Uri` and an optional KMS key. Without it nothing records what the model saw, so drift goes unnoticed.

Register the variant, then attach one target-tracking policy:

```python
aas = boto3.client("application-autoscaling")
target = dict(ServiceNamespace="sagemaker", ResourceId=f"endpoint/{endpoint}/variant/{variant}",
              ScalableDimension="sagemaker:variant:DesiredInstanceCount")
aas.register_scalable_target(**target, MinCapacity=1, MaxCapacity=4)
aas.put_scaling_policy(**target, PolicyName="invocations-per-instance", PolicyType="TargetTrackingScaling",
    TargetTrackingScalingPolicyConfiguration={"TargetValue": 100.0, "ScaleInCooldown": 300, "ScaleOutCooldown": 300,
        "PredefinedMetricSpecification": {"PredefinedMetricType": "SageMakerVariantInvocationsPerInstance"}})
```

- `SageMakerVariantInvocationsPerInstance` counts invocations per instance per minute. Set the target from a load test: max RPS, times a safety factor (start at 0.5), times 60.
- Count invocations, not records. With one call per record, a target of 100 adds an instance for every 100 or so transactions a minute and reaches a maximum of 6 at about 600; one call per 100-record batch carries 100 times as many.
- A minimum of 2 starts the second instance at once (about 5 minutes in testing) and doubles the idle cost. Scaling reacts to metrics after a cooldown, so for known peaks, schedule a higher minimum beforehand.
- An update that changes the instance type of a variant with auto scaling fails; changing only its model is allowed. Deregister, update and register again, or keep variant names and instance types the same when you roll a fix.

## Batch transform

- A transform job needs a model, not an endpoint, and runs only as long as the job; a small one on ml.m5.xlarge finished in about 3 minutes in testing. Prefer it for scheduled scoring over an endpoint left running after the notebook.
- Work is split by S3 object, so one input file on several instances leaves all but one idle. `BatchStrategy=MultiRecord` packs records up to `MaxPayloadInMB`, at most 100 MB per mini batch.

## Serving a LoRA adapter on SageMaker

Ship only the adapter and the serving code, tarred to S3: `adapter_model.bin` and `adapter_config.json`, `serving.properties`, a `requirements.txt` pinned to the training versions of transformers, peft and bitsandbytes, and a `model.py` whose `handle(inputs)` loads the 8-bit base and `PeftModel` once, then generates. `serving.properties` holds `engine=Python`, `option.entryPoint=model.py`, `option.adapter_checkpoint=<adapter folder>` and `option.adapter_name=<name>`. The base model downloads when the endpoint starts. Those keys worked with the DJL image below. `option.adapter_checkpoint` appears in neither the DJL docs nor the djl-serving source (searched 2026-11-08), and the current LMI docs serve adapters through `option.enable_lora` and inference components, so treat the two keys as specific to that image and check them before you copy this.

```python
import boto3
from sagemaker import Model, image_uris
from sagemaker.djl_inference import DJLPredictor     # SageMaker Python SDK v2

image = image_uris.retrieve(framework="djl-deepspeed", version="0.22.1", region=region)   # an older image; see the LMI docs for current ones
model = Model(image_uri=image, model_data="s3://BUCKET/lora_model.tar.gz", role=role_arn,
              predictor_cls=DJLPredictor, name=name)
model.deploy(1, "ml.g4dn.2xlarge", endpoint_name=name, wait=False)
boto3.client("sagemaker").get_waiter("endpoint_in_service").wait(EndpointName=name)
```

- `deploy(wait=False)` runs CreateModel, CreateEndpointConfig and CreateEndpoint. The model is listed within seconds, long before the endpoint is InService.
- An endpoint on ml.g4dn.2xlarge was InService about 7.5 minutes after `deploy()`. Much more than 10 minutes usually means it failed, so read its CloudWatch logs.
- The `endpoint_in_service` waiter polls every 30 s up to 120 times (60 minutes), and fails on Failed or a ValidationException (the botocore waiter model). `aws sagemaker wait endpoint-in-service` does the same from a shell. Don't poll with a bare `while status not in ("InService", "Failed")`: an endpoint that goes OutOfService loops it forever, the same trap as a state machine that waits on unknown states.
- A serving `requirements.txt` that pins `transformers==4.28.1` and `peft==0.3.0` while training used `transformers>=4.38` and `peft>=0.7` can stop the adapter loading.

## Invoking the endpoint from Lambda

API Gateway (REST, `POST /generate`) calls a Lambda that reads `ENDPOINT_NAME` and calls `InvokeEndpoint` with `{"inputs": prompt}`. To serve a new model, change that variable; the code and the API stay the same. `UpdateFunctionConfiguration` replaces every variable, so merge first (see `models-and-prompts.md`).

The usual first version sends `Access-Control-Allow-Origin: *` and has no error handling. A version that follows `serverless-apps.md`:

```python
import json, logging, os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ReadTimeoutError

from summarize_api import response   # scripts/summarize_api.py: CORS only for ALLOW_ORIGIN

smr = boto3.client("sagemaker-runtime", config=Config(          # stays under a REST API's 29 s
    connect_timeout=3, read_timeout=25, retries={"total_max_attempts": 1, "mode": "standard"}))
STATUS = {"ThrottlingException": 429, "ModelNotReadyException": 503, "ServiceUnavailable": 503}

def lambda_handler(event, context):
    try:
        prompt = str(json.loads(event.get("body") or "{}").get("prompt", "")).strip()
    except (ValueError, AttributeError):
        return response(400, {"error": "body must be a JSON object"})
    if not 0 < len(prompt) <= 4000:
        return response(400, {"error": "prompt must be 1 to 4000 characters"})
    try:
        out = smr.invoke_endpoint(EndpointName=os.environ["ENDPOINT_NAME"], ContentType="application/json",
                                  Body=json.dumps({"inputs": prompt}))      # the DJL handler reads "inputs"
        return response(200, {"output": json.loads(out["Body"].read())})
    except ReadTimeoutError:
        return response(504, {"error": "model timed out"})
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        logging.getLogger().warning("invoke_endpoint %s %s", code, e.response.get("OriginalStatusCode", ""))
        return response(STATUS.get(code, 502), {"error": "model call failed"})
    except ValueError:
        return response(502, {"error": "model reply was not JSON"})
```

| Error code | Meaning | Return |
|---|---|---|
| `ValidationError` | A bad request, or no such endpoint. The message can name the account | 502 |
| `ModelError` | The container returned 4xx or 5xx. Carries `OriginalStatusCode`, `OriginalMessage` and `LogStreamArn` | 502; log the status code and look in the log stream |
| `ModelNotReadyException` | A serverless variant still provisioning, or a multi-model endpoint still loading | 503, retry later |
| `ServiceUnavailable`, `InternalFailure` | Service side | 503 or 502 |
| `ReadTimeoutError` (botocore) | No reply within `read_timeout` | 504 |

Sources: botocore's SageMaker Runtime error shapes, and the SageMaker developer guide (InvokeEndpoint replies within 60 s, so behind a 29 s REST API keep the read timeout under 29 s). Log codes, never message text. Scope the role's `sagemaker:InvokeEndpoint` to that endpoint's ARN, as with model ARNs. From a private subnet, add the `sagemaker.runtime` endpoint (see `network-and-iam.md`).

## Scoring behind an API

- A scoring API can answer from three layers, fastest first: the API Gateway stage cache (about 0.25 s), a DynamoDB result under 30 days old (about 0.8 s) and the endpoint (1 to 3 s).
- A stage cache indexes responses by the cache-key parameters you declare. In testing, a `GET /company/score/{company_id}` method that declared none served every company the first cached company's rating for the 60 s TTL, with HTTP 200. Declare `method.request.path.company_id`, add it to the integration's `cacheKeyParameters`, redeploy, and test with two IDs inside one TTL. The rest of the cache rules are in `serverless-apps.md`.
- In the cache-aside Lambda, return 404 for an unknown ID (a bare `KeyError` becomes a 502) and build JSON with `json.dumps` (string concatenation breaks on a quote in a name). Write back with `ConditionExpression="attribute_exists(id)"` so a miss can't create a phantom item, and still return the score when that write fails.
- Log the ID and where the answer came from, not whole events or the document text being scored.

## Scoring on a stream

A Kinesis consumer that calls the endpoint once per record inside Lambda's default 3 s timeout times out on every batch, and with unbounded retries the shard never gets past its first batch. In testing, 3 frauds were stored 22 times and about 997 transactions were never scored, while a check that only looked for stored frauds passed.

- Linear learner takes many `text/csv` rows in one request and returns one `predictions` entry per row (`score` and `predicted_label` for binary), so score a batch in one call. Size the timeout to the worst batch plus a cold start.
- Key stored results on the Kinesis `eventID` with `attribute_not_exists(id)`, so a retried batch can't store a record twice. Random `uuid1` ids duplicate it on every retry.
- Partition on the card or account. ParallelizationFactor runs up to 10 batches per shard, in order per partition key, so a constant key leaves it nothing to spread.
- `MaximumRetryAttempts` and `MaximumRecordAgeInSeconds` default to -1, which means infinite. Bound them and add bisect, partial batch responses and an on-failure destination (`data-for-agents.md`).
- Threshold the score in the consumer to move the operating point without retraining, and require a finite score: NaN reads as "not fraud", and DynamoDB rejects it.
- Store a transaction reference rather than the raw row, with ISO 8601 UTC times rather than a local `%d/%m/%Y` date.

```python
def score_rows(rows: list[str], invoke) -> list:
    """One call for the batch (CSV lines, no line breaks); per row only if that fails, so a bad row fails alone."""
    try:
        preds = invoke("\n".join(rows)).get("predictions")
        if isinstance(preds, list) and len(preds) == len(rows):
            return preds
    except Exception as err:
        log.warning("batch call failed: %s", type(err).__name__)
    out = []
    for row in rows:
        try:
            out.append(invoke(row)["predictions"][0])
        except Exception as err:
            out.append(err)
    return out
```

## Step Functions for ML

- Use `createTrainingJob.sync` rather than a background notebook. A notebook that "trained" for 15 minutes left its instance running; that execution took 15 min 12 s, with 24 transitions and 6 polls of 150 s, and the endpoint was still Creating more than 15 minutes after it succeeded.
- `.sync` exists only for job-style integrations. `createEndpoint` returns as soon as the request is accepted, so poll it. This definition passes `scripts/asl_lint.py`:

```json
{
  "StartAt": "Create endpoint",
  "TimeoutSeconds": 3600,
  "States": {
    "Create endpoint": {
      "Type": "Task",
      "Resource": "arn:aws:states:::sagemaker:createEndpoint",
      "Parameters": {"EndpointName.$": "$.EndpointName", "EndpointConfigName.$": "$.EndpointConfigName"},
      "ResultPath": null,
      "Next": "Wait for endpoint"
    },
    "Wait for endpoint": {"Type": "Wait", "Seconds": 60, "Next": "Describe endpoint"},
    "Describe endpoint": {
      "Type": "Task",
      "Resource": "arn:aws:states:::aws-sdk:sagemaker:describeEndpoint",
      "Parameters": {"EndpointName.$": "$.EndpointName"},
      "ResultSelector": {"Status.$": "$.EndpointStatus"},
      "ResultPath": "$.endpoint",
      "Next": "Endpoint ready?"
    },
    "Endpoint ready?": {
      "Type": "Choice",
      "Choices": [
        {"Variable": "$.endpoint.Status", "StringEquals": "InService", "Next": "Done"},
        {"Or": [{"Variable": "$.endpoint.Status", "StringEquals": "Creating"},
                {"Variable": "$.endpoint.Status", "StringEquals": "Updating"}],
         "Next": "Wait for endpoint"}
      ],
      "Default": "Endpoint failed"
    },
    "Endpoint failed": {"Type": "Fail", "Error": "EndpointFailed"},
    "Done": {"Type": "Succeed"}
  }
}
```

- Loop only on the "still working" states (Creating, Updating) and send everything else, including Failed, OutOfService and RollingBack, to the Default exit. A loop that maps Stopped to Pending can run forever.
- `ResultPath: "$.x"` nests a result. The next state must read `$.x.Field`, not `$.Field`, and `asl_lint.py` flags the mismatch.

```
python scripts/asl_lint.py definition.json --expect "Train,Create model,Create endpoint"
aws stepfunctions describe-state-machine --state-machine-arn ARN --query definition --output text | python scripts/asl_lint.py -
```

Exit 0 means no findings, 1 means findings, and 2 means the input isn't a state machine.

The data flow from training to model, as a fragment with only the fields that carry it:

```json
"Train": {"Resource": "arn:aws:states:::sagemaker:createTrainingJob.sync", "ResultPath": "$.train"},
"Create model": {"Resource": "arn:aws:states:::sagemaker:createModel", "Parameters": {"PrimaryContainer": {
    "Image": "INFERENCE_IMAGE_URI", "ModelDataUrl.$": "$.train.ModelArtifacts.S3ModelArtifacts"}}}
```

- Use a Standard workflow. Express workflows support neither `.sync` nor `.waitForTaskToken` (aws-core:aws-serverless `orchestration.md`).
- Train with a training image. An inference image such as DJL as the training image, with a 300-second limit, can't produce a model.
- Retry the SageMaker states on `ThrottlingException` and `SageMaker.AmazonSageMakerException`; a 5 s interval, 60 attempts and a backoff rate of 1.25 worked.
- A readiness check on an S3 artifact must also check its age. A status Lambda that accepts any object at the key passes at once on an artifact left by an earlier run. Compare `LastModified` with the run start, or write to a run-specific key.
- A Choice with no Default fails with `States.NoChoiceMatched` when nothing matches.
- With the Step Functions Data Science SDK, `Workflow.create()` doesn't update an existing machine: stepfunctions 2.3.0 logs an error and returns the existing ARN. A timestamped name makes a new machine on every build, and in `strftime`, `%m` is the month and `%M` the minutes.

## CI/CD

- CodePipeline can deploy the workflow without running it, and a build that timestamps the machine name creates a new state machine every time. Decide which you want, and start the execution explicitly if needed.
- In the pipeline's Role ARN search box, the first option is "Use: typed text". Picking it stores a bare name, and Create fails at the end with `roleArn ... must satisfy regular expression arn:aws...`. Choose the entry that shows the full ARN.
- Create project opens CodeBuild in a pop-up that shows a "leave page?" dialog as it closes. Accept it; the project already exists. Creating the pipeline also starts its first run. An S3 source makes the console create an EventBridge rule with `PollForSourceChanges=false`.
- Pin build dependencies exactly. A buildspec that installed `sagemaker<3.0`, `setuptools<70` and `stepfunctions` 2.3.0 passed while pip reported conflicts.

## Cost

- A Personalize recommender bills every hour it exists. Delete it when you're done.
- Notebook instances bill until stopped. Use training jobs, or a lifecycle config that stops idle notebooks.
- A lifecycle config that starts training with `nohup ... &` returns at once, and nothing stops the instance afterwards; an ml.g5.4xlarge stayed InService that way.
- Metric libraries can be big: the Regard metric downloads about 880 MB.
- Real-time endpoints bill per instance-hour until deleted. Give each test endpoint an owner and delete it, with its endpoint config, when the test ends.
- An API Gateway cache bills by the hour for its size from the moment it is provisioned, used or not, and isn't in the Free Tier.

## Doc sources

- SageMaker training and processing: sagemaker/latest/dg/model-train-storage-env-var-summary.html, byoc-input-and-output.html, mxnet.html (SDK v3), ll_hyperparameters.html, LL-in-formats.html; APIReference/API_CreateTrainingJob.html; the SageMaker Python SDK README (v3 breaking changes)
- Registry: sagemaker/latest/dg/model-registry-approve.html
- Hosting: sagemaker/latest/APIReference/API_ProductionVariant.html (weights, InstancePools, timeouts), API_DescribeEndpoint.html (Failed), API_DataCaptureConfig.html, API_runtime_InvokeEndpoint.html (6 MB body); sagemaker/latest/dg/async-inference-troubleshooting.html (1 GB payloads, worker settings); cli/latest/reference/sagemaker/update-endpoint.html
- Containers: sagemaker/latest/dg/inference-pipeline-troubleshoot.html (ECR pull policy), autopilot-llms-finetuning-deploy-models.html (TGI request); the TGI launcher reference and `sagemaker-entrypoint.sh` in the Hugging Face text-generation-inference repository
- Auto scaling: sagemaker/latest/dg/endpoint-auto-scaling-add-code-define.html, endpoint-scaling-loadtest.html, endpoint-scaling-update.html; autoscaling/application/userguide/application-auto-scaling-tutorial.html (scheduled actions)
- Batch transform: sagemaker/latest/dg/batch-transform.html, hosting-faqs.html
- API Gateway cache: apigateway/latest/developerguide/api-gateway-caching.html
- Lambda and Kinesis: lambda/latest/dg/services-kinesis-parameters.html, with-kinesis.html, configuration-timeout.html
- NumPy: the NumPy 2.0 migration guide (pickled files)
- Error shapes and waiters: botocore's SageMaker Runtime model and `endpoint_in_service` waiter; aws-core:aws-serverless `orchestration.md`
