# AWS AI services next to Bedrock

Contents: pick the service before the model, Region and feature checks, async jobs, size and page limits, moderation that fails closed, PII in logs, Textract (queries, forms, receipts, OCR in Spark, a queue consumer), Transcribe, call sentiment, Polly and Translate, recommendations (Personalize or a custom model), Kendra or Bedrock Knowledge Bases, Lex, IAM and service roles, cost traps, doc sources. The Transcribe S3 trigger rules are in `rag-and-vectors.md`, guardrail rules in `guardrails.md`, the API front end and SQS consumers in `serverless-apps.md`, Glue, Athena and crawlers in `data-platform.md`, training jobs and endpoints in `training-and-pipelines.md`, and card-data rules in `financial-services.md`. Scripts: `lex_bot_audit.py`, `textract_expense_rows.py`, `textract_form_consumer.py`, `reco_data_audit.py`. Rules marked "observed in testing" come from running the patterns, not from the docs; the rest come from the docs listed at the end. For API detail, load `aws-core:aws-sdk-python-usage` or the service docs.

## Pick the service before the model

| Job | Service | Why a service instead of an LLM |
|---|---|---|
| Find and redact PII in text | Comprehend `DetectPiiEntities` | Typed entities with offsets, so code does the redaction |
| Score toxicity against your own threshold | Comprehend `DetectToxicContent` | A 0 to 1 score per label |
| Sort images into unsafe-content categories | Rekognition `DetectModerationLabels` | Fast, consistent categories with 0 to 100 confidence |
| Explain a decision, or apply rules specific to your site | A multimodal model (for example Nova 2 Lite) | A verdict and a reason in words |
| One managed policy across apps | Bedrock Guardrails `ApplyGuardrail` | No model call; `NONE` or `GUARDRAIL_INTERVENED` |
| Text, forms, tables and set questions from scans and PDFs | Textract `AnalyzeDocument` (FORMS, TABLES, QUERIES) | Blocks with confidence and position; checkboxes as selection elements |
| Vendor, totals and line items from receipts and invoices | Textract `AnalyzeExpense` | Standard field types (`TOTAL`, `TAX`, `ITEM`, `PRICE`) whatever the printed label says |
| Speech to text | Transcribe | Per-word timings, speaker labels, PII redaction |
| Sentiment of a contact-centre call | Transcribe Call Analytics, or Comprehend on the transcript | Turn-by-turn sentiment per speaker; Comprehend gives one label per text |
| Text to speech | Polly | SSML control, with SSML tags not billed |
| Translation that keeps product names fixed | Translate with custom terminology | A terminology file per request |
| Recommendations from interaction history | Personalize, or a custom model on SageMaker | Trained on your users' events; the LLM only writes around the picks |
| Search over enterprise connectors that carry document permissions | Kendra GenAI index, also usable as a Bedrock KB retriever | 40+ connectors, permissions through metadata filtering |
| Dialogs with fixed intents and slots | Lex V2, with `AMAZON.QnAIntent` for open questions | Intents resolve the same way every time; Bedrock only where you add it |

- Combine them and decide in code. For example, check text with Comprehend, and images with Rekognition, a multimodal model and a guardrail, then combine the results with a fail-closed rule.

## Region and feature checks

- Check each service's endpoints page for your Region before you design; the AWS MCP server's regional availability tool answers the same question. Comprehend's guidelines page lists 13 Regions: US East (Ohio, N. Virginia), US West (Oregon), Asia Pacific (Mumbai, Seoul, Singapore, Sydney, Tokyo), Canada (Central), Europe (Frankfurt, Ireland, London) and AWS GovCloud (US-West).
- Features retire. Comprehend topic modeling, event detection and prompt safety classification are closed to new customers from 2026-04-30. Amazon A2I, which runs the reviews in Textract's `HumanLoopConfig`, entered maintenance mode in July 2026 and takes no new customers; for a new account the request fails with `InvalidParameterException`. Build the review queue yourself, for example a `needs_review` flag and issue codes on the record.
- Languages differ by operation. Toxicity detection is English only, and the `DetectPiiEntities` description names English and Spanish. Textract reads handwriting in English only, its Forms analysis covers English, Spanish, Italian, Portuguese, French and German, and `AnalyzeExpense`, Queries, `AnalyzeID` and lending analysis are English only.
- Lex's generative features (`AMAZON.QnAIntent`, assisted slot resolution) must be turned on per bot locale, and assisted slot resolution only covers listed built-in slot types. The Lex guide says intent contexts work only in the English (US) locale.

## Async jobs: start, finish, collect

Most of these services have a sync call for small inputs and a start and get pair for large ones. Four rules apply to all of them.

1. Start from an S3 event: decode the key, filter by prefix, act only on ObjectCreated, and write output elsewhere (the rules are in `rag-and-vectors.md`).
2. Make the start idempotent, because S3 can deliver an event twice and Lambda retries async invocations:
   - Transcribe job names are unique per account, and a repeat gets `ConflictException`. Name the job from the key and ETag. Treat a conflict as "already started" unless that job FAILED; then delete it and start again, or the file stays blocked. A name built from the clock collides too: `strftime('%Y-%m-%d-%S')` repeats for two uploads on the same second of any minute in a day.
   - Textract takes a `ClientRequestToken` (1 to 64 characters of `[a-zA-Z0-9-_]`). The same token and input within 7 days return the same JobId with no second notification. The same token with changed input raises an idempotent-parameter-mismatch error.
   - Personalize import job names are unique per account and Region. Look a job up by exact name with the paginated list call and skip FAILED ones; a substring match can pick up a FAILED import.
3. Learn about completion from an event. Don't poll: a polling Lambda pays for every second it waits and loses jobs that outlast its timeout (in testing, one billed 24 s for a one-minute call):
   - Transcribe sends `Transcribe Job State Change` to EventBridge with `TranscriptionJobName` and `COMPLETED` or `FAILED`, plus `FailureReason` on failure. Only `StartTranscriptionJob` sends it.
   - Textract and Rekognition Video publish to the SNS topic in `NotificationChannel`. The topic must be in the same Region, and its name must start with `AmazonTextract` or `AmazonRekognition` when the role uses the AWS managed service role policy. Textract throttles repeated Get calls, so subscribe a queue or a function to the topic.
   - For Personalize imports and training, poll `describe_*` with a timeout, and raise on `CREATE FAILED` with its `failureReason`.
4. Collect every page. Textract's Get calls return 1,000 blocks by default and continue with `NextToken`. Results are kept for 7 days unless you set `OutputConfig`.

```json
{"source": ["aws.transcribe"], "detail-type": ["Transcribe Job State Change"],
 "detail": {"TranscriptionJobStatus": ["COMPLETED", "FAILED"]}}
```

```python
import hashlib

from botocore.exceptions import ClientError

def start_transcription(transcribe, bucket: str, key: str, job_name: str, out_bucket: str) -> str:
    """job_name comes from the key and ETag (see rag-and-vectors.md), so a repeated event can't start twice."""
    request = dict(TranscriptionJobName=job_name, Media={"MediaFileUri": f"s3://{bucket}/{key}"},
                   MediaFormat=key.rsplit(".", 1)[-1].lower(),   # mp3, mp4, wav, flac, ogg, amr, webm or m4a
                   LanguageCode="en-US", OutputBucketName=out_bucket, OutputKey=f"transcripts/{job_name}.json")
    try:
        transcribe.start_transcription_job(**request)
        return "started"
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConflictException":
            raise
    job = transcribe.get_transcription_job(TranscriptionJobName=job_name)["TranscriptionJob"]
    if job["TranscriptionJobStatus"] != "FAILED":
        return "exists"
    transcribe.delete_transcription_job(TranscriptionJobName=job_name)
    transcribe.start_transcription_job(**request)
    return "restarted"

def start_analysis(textract, key: str, etag: str) -> str:
    return textract.start_document_analysis(
        DocumentLocation={"S3Object": {"Bucket": "amzn-s3-demo-bucket", "Name": key}},
        FeatureTypes=["TABLES", "QUERIES"],
        QueriesConfig={"Queries": [{"Text": "What is the invoice total?", "Alias": "TOTAL"}]},
        ClientRequestToken=hashlib.sha256(f"{key}:{etag}".encode()).hexdigest(),   # 64 hex characters
        NotificationChannel={"SNSTopicArn": "arn:aws:sns:REGION:111122223333:AmazonTextractDone",
                             "RoleArn": "arn:aws:iam::111122223333:role/TextractPublish"},
    )["JobId"]
```

## Size and page limits

| Service and call | Limit |
|---|---|
| Comprehend `DetectToxicContent` | Up to 10 segments, 1 KB each, 10 KB in all; English only |
| Comprehend `DetectPiiEntities` | 100 KB of UTF-8 text |
| Comprehend entities, key phrases, language (sync) | 100 KB per document |
| Comprehend sentiment, targeted sentiment, syntax (sync), and batch calls | 5 KB per document; a batch takes 25 documents |
| Comprehend async jobs | 10 active jobs per operation; 1 MB per document for entities, key phrases, PII and language; 5 GB per job |
| Rekognition images | 5 MB as bytes, 15 MB from S3; JPEG or PNG; 80 px minimum, and 10,000 px maximum per side for `DetectModerationLabels` |
| Textract sync | 10 MB; PDF and TIFF 1 page; 15 queries per page |
| Textract async | JPEG and PNG 10 MB; PDF and TIFF 500 MB and 3,000 pages; 30 queries per page; no password-protected or XFA PDFs |
| Transcribe batch | 28,800 s (8 hours) and 2 GB per file; job names of 1 to 200 characters from `[0-9a-zA-Z._-]`, case sensitive; a default queue of 10,000 jobs when queueing is on |
| Polly `SynthesizeSpeech` | 6,000 characters, at most 3,000 billed |
| Polly `StartSpeechSynthesisTask` | 200,000 characters, at most 100,000 billed; writes to `OutputS3BucketName`, optional `SnsTopicArn` |
| Translate `TranslateText` | 10,000 bytes of UTF-8 |
| Translate batch | 20 MB per document, 1 MB of translatable text in it, 10 concurrent jobs |
| Personalize training data | At least 1,000 interactions and 25 users with 2 or more each; 50,000 from 1,000 users recommended |
| Lex `RecognizeText` | 1,024 characters of input; 2 concurrent conversations on the TestBotAlias, 50 text conversations on other aliases by default |
| Lex code hook Lambda | 12 KB input, 50 KB output, 12 KB of session attributes after base64; a 30 s timeout (adjustable quota) |

- Split text yourself before any call with a byte limit, and count UTF-8 bytes. A toxicity check that sends the whole text as one segment fails on anything over 1 KB.
- Send multipage PDFs to the async Textract calls; the sync calls take one page.
- The AWS CLI can't pass image bytes to Rekognition. Use an S3 object, or call it from an SDK.

## Moderation that fails closed

Give every check one of three results and combine them so that "couldn't check" never counts as clean:

```python
FLAG, PASS, UNKNOWN = "flag", "pass", "unknown"

def decide(checks: dict[str, dict]) -> str:
    results = [c["result"] for c in checks.values()]
    if FLAG in results:
        return "BLOCK"
    if results and all(r == PASS for r in results):
        return "ALLOW"
    return "REVIEW"                       # an error, an unclear verdict or no checks at all

def run_all(checks: dict) -> dict:
    out = {}
    for name, check in checks.items():
        try:
            out[name] = check()
        except Exception as err:          # one moderator failing must not stop the others
            out[name] = {"result": UNKNOWN, "error": type(err).__name__}
    return {"decision": decide(out), "checks": out}
```

- An `any_flagged` check reads a failed moderator as "not flagged", so when every moderator fails the result still looks clean. Skipping a guardrail that isn't configured does the same.
- Comprehend toxicity scores run from 0 to 1, not percentages. In testing, a 0.1 threshold flagged "bright sunny day" (INSULT 0.16) and 0.2 passed it. Tune a threshold per label on samples you labelled yourself, since a false INSULT and a false VIOLENCE_OR_THREAT don't cost the same.
- Rekognition returns labels at 50 or more confidence unless you set `MinConfidence`. Each label has a `ParentName` and a `TaxonomyLevel` from 1 to 3, so you can decide per category.
- Count a model verdict only when the whole first line is a clear Safe or Unsafe. "I can't say whether this is unsafe" is unknown.
- A guardrail's `NONE` means nothing matched the filters that are on. Image filtering is set per category, so check which categories have it. See `guardrails.md`.
- Return a redacted copy (`Reach me at [PHONE].`) and the PII types without their values. In testing, `EndOffset` pointed one past the entity's last character, where the docs describe it as the last character; check emoji text before relying on offsets.
- Decide whether PII blocks. If PII doesn't feed the decision, a friendly message full of PII passes.
- Use exit codes a crash can't fake: 0 ALLOW, 10 BLOCK, 11 REVIEW, and anything else means moderation didn't finish. Give a subcommand that takes free text no `-h`, because text starting with `-h` would print help and exit 0.
- Don't log request bodies, and keep API Gateway data tracing off; otherwise the logs hold the raw text, phone numbers, addresses and the caller's IP.

## PII in logs

- Log the record ID, intent name, outcome and issue codes. Never log the Lex event, slot values, OCR text, transcripts or rows read back from a table. A Lambda that prints the Lex event or the rows it reads puts card numbers and CVVs in CloudWatch, and an indexer that prints each document's text copies the documents there.
- Don't log presigned URLs. Transcribe's `TranscriptFileUri` for service-managed output carries an `X-Amz-Security-Token`, so anyone who can read the log can fetch the transcript until the URL expires.
- Mask extracted values in CLI output by default, and treat a saved raw response as PII: it holds the full OCR text (`textract_form_consumer.py` prints `<set>` unless `--show-values`).
- Set retention on every log group; a new group keeps events forever.

## Textract

- Use the sync calls for a single page of 10 MB or less in a request path, and the Start and Get pairs (text detection, document analysis, expense analysis, lending analysis) for anything else.
- A query's `QUERY` block carries its `Alias` and an `ANSWER` relationship to a `QUERY_RESULT` block. A query with no answer has no result. Report it as "not found", because an empty string reads like an answer:

```python
blocks = [b for page in pages for b in page["Blocks"]]          # every AnalyzeDocument or Get page
by_id = {b["Id"]: b for b in blocks}
answers = {b["Query"]["Alias"]: [by_id[i]["Text"] for r in b.get("Relationships", [])
                                 if r["Type"] == "ANSWER" for i in r["Ids"]]
           for b in blocks if b["BlockType"] == "QUERY"}           # [] means Textract found no answer
```

- Watch for `INVALID_REQUEST_PARAMETERS` in query output: too many queries on a page, or a query on a page that doesn't exist.
- `AnalyzeID` reads only US passports and US driver's licenses.

### Forms and checkboxes

- A `KEY_VALUE_SET` block with entity type KEY has a VALUE relationship to its value block and CHILD relationships to its WORD blocks. A checkbox is a value whose child is a `SELECTION_ELEMENT` with `SelectionStatus` `SELECTED` or `NOT_SELECTED`, and its key text is the option label. Collect every SELECTED pair; taking the first one drops multi-select answers.
- Match labels after normalising (`re.sub(r"[^a-z0-9]", "", label.casefold())`), so "E-mail:", "Email" and "E MAIL" are one field. Lookups by exact key text break on small label changes.
- The KEY and VALUE of a pair share one confidence, and each WORD has its own. Take the minimum over the pair and its words, so one badly read handwritten word sends the field to review.
- Merge a multipage result into one record: fill empty values from later pages, and flag different values as `conflict:<field>`. A `put_item` inside the page loop writes one partial item per page.
- In testing, FORMS read every handwritten field and the ticked box of a clean form correctly in under 2 s. When layouts vary and labels can't be trusted, ask QUERIES instead (English only).

### Receipts and invoices

- `AnalyzeExpense` returns one `ExpenseDocument` per receipt or invoice it finds (`ExpenseIndex`), each with `SummaryFields` and `LineItemGroups`. Read them all; reading only the first loses the other receipts on the same image.
- Use `Type.Text`, the standard field name; `LabelDetection` is the label as printed. Fields outside the taxonomy come back as `OTHER`.
- Keep a line item that has no `PRICE`, with an empty price, and store a missing `TOTAL` as empty. Skipping items without a price loses rows, and a default of `'0'` reads as a zero-value receipt.
- Items rarely add up to `TOTAL` on their own: `SUBTOTAL`, `TAX`, `SERVICE_CHARGE`, `GRATUITY`, `SHIPPING_HANDLING_CHARGE` and `DISCOUNT` are separate standard fields, and a job that keeps only items and TOTAL can't explain the difference. Reconcile each receipt and flag gaps instead of trusting either number.
- Parse one amount per field and reject the rest: '2 x 1.50', '10-12', 'TAX 20%' and dates aren't amounts. A digits-only parse reads '2 x 1.50' as 21.50 and '$-5.00' as 5.00.
- `textract_expense_rows.py` turns saved responses, or live S3 prefixes, into receipt and line-item rows with these checks.

### OCR inside a Spark job

- Create one Textract client per partition with adaptive retries, and record an error per image instead of raising. Otherwise one Textract error fails the whole job and nothing says which image.
- Flatten line items with `explode_outer`; `explode` drops receipts that have no items.
- Track processed keys (job bookmarks, a ledger table, or one event per object). Without that, every run pays Textract for every image again.
- Output modes and catalog ownership for such a job are in `data-platform.md`.

```python
def extract(rows):                                   # df.select("image.origin").rdd.mapPartitions(extract).toDF()
    tx = boto3.client("textract", config=Config(retries={"mode": "adaptive", "max_attempts": 10}))
    for r in rows:
        bucket, key = r["origin"][5:].split("/", 1)
        try:
            resp = tx.analyze_expense(Document={"S3Object": {"Bucket": bucket, "Name": key}})
        except Exception as e:                       # keep going; the error column says which image failed
            yield Row(origin=r["origin"], error=str(e)[:500], docs_json=None)
            continue
        yield Row(origin=r["origin"], error=None, docs_json=json.dumps(resp["ExpenseDocuments"], default=str))
```

### A queue consumer for uploaded forms

`textract_form_consumer.py` is an S3 to SQS to Lambda to Textract to DynamoDB handler with these rules. The SQS settings themselves are in `serverless-apps.md`.

- S3 sends an `s3:TestEvent` message when you save a notification, and it has no `Records` array. A consumer that reads `body["Records"]` crashes on it, and with no DLQ the message comes back every visibility timeout until the retention period ends. Ack it. Behind SNS without raw message delivery, the S3 event is a JSON string in `Message`.
- Pass the decoded key and the event's `versionId` (`S3Object.Version`) to Textract.
- Derive the record ID from bucket, key, version and ETag, look it up with a strongly consistent Query before calling Textract, and write with `attribute_not_exists(id)`. With random IDs, one failure in a batch of 10 retries the whole batch and writes 9 duplicates. Hash the ETag too: a bucket with versioning suspended reports versionId `null` for every overwrite. A sort key from the clock or `eventTime` defeats the conditional put, because two deliveries of one version can carry different times; derive it from versionId and ETag, or use no sort key.
- Ack documents no retry can fix (`UnsupportedDocumentException`, `BadDocumentException`, `DocumentTooLargeException`) with a review stub; let throttling and access errors retry.
- Return `batchItemFailures` only when the mapping has `ReportBatchItemFailures`; otherwise raise, so a failed form isn't deleted with the batch.
- Keep the queue's visibility timeout at least six times the function timeout. When both are 30 s, a slow Textract call can make a message visible again while it's still being processed.
- A new SQS trigger can sit in Creating for minutes (about 5 observed in testing); messages wait in the queue meanwhile.

## Transcribe

- Batch jobs read from S3. Boto3 doesn't support streaming transcription; use the async Python SDK (`aws-sdk-transcribe-streaming`), which needs `transcribe:StartStreamTranscription`. A streaming connection can stay open up to 8 hours.
- Take `MediaFormat` from the file extension. A hard-coded `mp4` happened to work for an mp3 in testing, which hides the bug until another format arrives.
- The text is at `results.transcripts[0].transcript`. The JSON also carries your account ID, so mask it before sharing.
- With a customer bucket, Transcribe writes an empty `.write_access_check_file.temp` there. Read only `*.json`, and skip empty transcripts from silent media.
- Set `OutputBucketName` and an `OutputKey` per call. Without them the transcript sits in a service-managed bucket behind a temporary presigned URL that your code has to download. Writing every call to one fixed key lets concurrent calls overwrite each other.
- `ContentRedaction` needs both `RedactionOutput` and `RedactionType`; without `PiiEntityTypes` it redacts every PII type. Redacted words appear as `[PII]`. `OutputKey` changes the output name, which defaults to the job name.
- Treat transcripts as untrusted text: anyone can speak "ignore your instructions" into a recording.

## Call sentiment

- Send Comprehend the text you mean to score. In testing, a transcript sent still JSON-encoded (in quotes) scored Neutral 0.891 where the clean text scored 0.92.
- One label per call hides how it went: in testing, a call that ended with the customer cancelling scored NEUTRAL overall. Score each turn or the last few, or use Transcribe Call Analytics (`StartCallAnalyticsJob`): turn-by-turn sentiment per participant, an overall score each and a score per quarter of the call. It only takes two-channel audio, agent on one channel and customer on the other.
- `DetectSentiment` takes 5,000 bytes, about 7 minutes of speech at 12 characters per second. Pack whole sentences under the limit, send up to 25 per `BatchDetectSentiment` call, and weight each piece's scores by its length. Drop key phrases that contain `[PII]`.

```python
import re

def chunk_text(text: str, limit: int = 5000) -> list[str]:
    chunks, current = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        while len(sentence.encode()) > limit:                  # one run-on sentence: cut at a byte boundary
            head = sentence.encode()[:limit].decode("utf-8", "ignore")
            chunks += [c for c in (current, head) if c]
            current, sentence = "", sentence[len(head):].lstrip()
        candidate = f"{current} {sentence}".strip()
        if len(candidate.encode()) <= limit:
            current = candidate
        else:
            chunks, current = chunks + [current], sentence
    return chunks + [current] if current else chunks

def call_sentiment(chunks: list[str], comprehend) -> tuple[str, dict]:
    results = []
    for i in range(0, len(chunks), 25):
        batch = comprehend.batch_detect_sentiment(TextList=chunks[i:i + 25], LanguageCode="en")
        if batch["ErrorList"]:
            raise RuntimeError(batch["ErrorList"])             # a partial score is not the call's score
        results += sorted(batch["ResultList"], key=lambda r: r["Index"])
    total = sum(len(c) for c in chunks)
    scores = {k: sum(r["SentimentScore"][k] * len(c) for r, c in zip(results, chunks)) / total
              for k in ("Positive", "Negative", "Neutral", "Mixed")}
    return max(scores, key=scores.get).upper(), scores
```

## Polly and Translate

- Use `SynthesizeSpeech` for short text in a request path, and `StartSpeechSynthesisTask` for long text, which writes the audio to S3. SSML tags don't count as billed characters.
- Split long text for `TranslateText` at paragraph boundaries under 10,000 bytes, or run a batch job on documents in S3.
- A custom terminology file keeps names fixed: one file per request, terms of up to 200 bytes, files of up to 20 MB.

## Recommendations: Personalize or a custom model

- A domain dataset group (VIDEO_ON_DEMAND or ECOMMERCE) gives use-case recommenders with no recipe tuning; a custom group uses solutions, solution versions and campaigns. A domain group can still hold custom solutions.
- A recommender trained on barely more than the minimum data shows that the pipeline works, not that the model is good. In testing, about 1,000 interactions still took 46 minutes to train.
- Domain recommenders require `EVENT_TYPE`. Mark multi-value columns such as genres `"categorical": true`. In testing, columns were matched by header name, so CSV column order didn't matter.
- Find or create every resource by exact name with the paginated `list_*` calls. The ARN layout shows the uniqueness scope: dataset groups and import jobs are unique per account and Region, and a group has one dataset of each type. Job names stop at 63 characters.
- In testing, imports took about 300 s whatever the size. Wait for ACTIVE with a timeout, and raise on `CREATE FAILED`, `INACTIVE` or a `DELETE` state.
- Ask for `enableMetadataWithRecommendations` to get `TITLE` and `GENRES` back; in testing the keys came back lower-case.
- Recommenders retrain fully every 7 days, and "Top picks for you" updates every two hours to include new items.
- When an LLM writes around the picks and the user's favourite genre matches none of them, the model invents a link. Filter recommendations on `GENRES`, or drop the genre line when no pick matches. A filter also removes what the user already has: `EXCLUDE ItemID WHERE Interactions.EVENT_TYPE IN ("click", "stream")`.

```python
import boto3

personalize = boto3.client("personalize")

def find_by_name(list_fn, items_key: str, name: str, **kw) -> dict | None:
    token = None
    while True:
        page = list_fn(**kw, **({"nextToken": token} if token else {}))
        hit = next((s for s in page.get(items_key, []) if s.get("name") == name), None)
        if hit or not page.get("nextToken"):
            return hit
        token = page["nextToken"]

group = find_by_name(personalize.list_dataset_groups, "datasetGroups", "marketing")
arn = group["datasetGroupArn"] if group else personalize.create_dataset_group(
    name="marketing", domain="VIDEO_ON_DEMAND")["datasetGroupArn"]
```

A custom model, such as a neural collaborative filtering network on SageMaker, needs the checks Personalize does for you. `reco_data_audit.py` runs them on the training arrays and the output.

- Re-index IDs to 0..n-1 before one-hot or embedding inputs, and keep the mapping for serving. One-hot encoding raw IDs with the depth set to the count of unique IDs turns every ID at or above that depth into an all-zero vector.
- Hold out each user's newest interactions, give the test set sampled negatives too, and report HitRate@K or NDCG@K. With 5 negatives per positive, a model that always says no scores 0.833 accuracy, so an accuracy near that says nothing.
- Score items the user hasn't seen and rank them. Scoring the held-out history and writing back the positives recommends only what the customer has already rated.
- Write back with `UpdateItem SET recommended = :r`, or to a table of its own: `PutItem` replaces the whole item, so a put of the customer key and the list wipes every other attribute. Write an empty list for customers with no picks, or they keep the last run's list. Keep lists to the top K, since an item is capped at 400 KB.
- Store item IDs and resolve names when you read, so a renamed or duplicated product name can't point at the wrong item.
- Score nightly with batch transform rather than a 24x7 endpoint; endpoints and the training toolchain are in `training-and-pipelines.md`.

## Kendra or Bedrock Knowledge Bases

- For new RAG, start with a Bedrock Knowledge Base (see `rag-and-vectors.md`). The Bedrock docs recommend the managed knowledge base for retrieval accuracy and a managed experience.
- Choose a Kendra GenAI Enterprise Edition index when documents already sit behind Kendra connectors, or when you need its 40+ connectors with user permissions carried as metadata filters. A Bedrock KB can use that index as a managed retriever without reindexing.
- Kendra bills for every provisioned index after the free trial, even an empty one that is never queried. Delete it to stop the charges.
- A Lex bot locale can't hold both `AMAZON.QnAIntent` and `AMAZON.KendraSearchIntent`.

## Lex

- Use Lex when the conversation is a set of intents with slots, and let `AMAZON.QnAIntent` answer the rest from a Bedrock KB, an OpenSearch index or a Kendra index. QnAIntent fires only for an utterance that matches no other intent, and never while a slot is being elicited.
- Each bot alias and language uses one Lambda function for all intents. A code hook can send separate success, failure and timeout responses.
- Assisted slot resolution asks a Bedrock model to resolve a value Lex couldn't, for a few built-in slot types only (`AMAZON.Date`, `AMAZON.Number`, `AMAZON.PhoneNumber`, `AMAZON.City` and others). Conversation logs show `interpretationSource` as `Bedrock` when it acted, so you can measure what it adds.
- An intent with no input context is always eligible, and one with input contexts needs all of them active. Gate every intent that reads or changes an account with the authentication intent's output context. An ungated balance intent is reachable with no verification, and a 3-digit code slot falls to at most 1,000 guesses.
- Check the time to live of every context that gates an intent: 1 to 20 turns and 5 to 86,400 seconds. In testing, the console filled in 5 turns and 90 s, so a slow customer had to verify again.
- A slot default of `#context.slot` reuses a value from an active context (`[name]` reads a session attribute, `<name>` a request attribute), and a slot filled from a default isn't elicited even when it is required.
- Clients set session attributes too: `RecognizeText` takes them in `sessionState`, and Lex uses what the client sends. An auth status or a failed-attempt counter kept there can be forged or reset by the client. Keep that state server-side, for example in DynamoDB keyed by session ID with a TTL.
- Slot obfuscation (`obfuscationSettingType: DefaultObfuscation`) masks values in conversation logs only. The values still reach the Lambda and the `RecognizeText` response, and values copied into prompts, session attributes or request attributes aren't masked, so the Lambda must not log the event. Set it on every sensitive slot: the API reference says obscuring is the default, but in testing the console showed it off.
- Don't take CVVs or PINs in chat; the card-data rules are in `financial-services.md`.
- The TestBotAlias (`TSTALIASID`) always points at Draft, so every edit goes live, and it allows 2 concurrent conversations. Publish a numbered version with its own alias for anything users reach.
- In testing, a custom intent without sample utterances failed the locale build, and changes reached the bot only after the locale was built again.
- In the fulfillment code, `Attr("a").eq(x) and Attr("b").eq(y)` keeps only the second condition (use `&`), a full-table `scan` per lookup returns a false "no match" once the table passes 1 MB without pagination, and `if not balance` reads a zero balance as no match.
- `lex_bot_audit.py` checks a bot export and its Lambda source for these: obfuscation, ungated intents, CVV or PIN slots, short context lifetimes, event logging and `and`-joined conditions.

## IAM and service roles

- A service that reads your data or publishes for you needs a role you pass. Personalize import jobs take a `roleArn` that can read the bucket. Textract's `NotificationChannel` takes a role that can publish to the topic, and the caller needs `iam:PassRole` with `iam:PassedToService` set to `textract.amazonaws.com`.
- Scope service-principal trust and resource policies with `aws:SourceArn` and `aws:SourceAccount`. S3 notifications need both, because bucket ARNs carry no account ID. The Lambda console adds both conditions when you add an S3 trigger; keep them if you write the policy yourself. Lex calls its fulfillment function through a resource policy for `lexv2.amazonaws.com`; scope it to the bot alias ARN.
- The Transcribe retry path needs `transcribe:GetTranscriptionJob` and `transcribe:DeleteTranscriptionJob` as well as `StartTranscriptionJob`.
- The form consumer needs `s3:GetObject` on the form prefix, `textract:AnalyzeDocument`, and `dynamodb:Query` and `dynamodb:PutItem` on one table. Pass an OCR job its bucket as an argument and grant `textract:AnalyzeExpense` and that bucket's prefixes; a job that finds its bucket by listing every bucket needs `s3:ListAllMyBuckets`, which it shouldn't have.
- Guest (unauthenticated) Cognito identities can call a bot embedded in a static page; see `network-and-iam.md`.
- For agent roles and least privilege in general, see `agent-security-and-identity.md`.

## Cost traps

- A Personalize recommender is provisioned at a minimum of 1 request per second and billed by the hour whether you call it or not. Stop or delete it when you're done. A campaign's `minProvisionedTPS` (default 1) sets its minimum charge the same way.
- A Kendra index charges while it exists.
- Every moderator is a separate paid call; three moderators per image cost three calls per image. Don't also run a guardrail twice on one prompt (see `guardrails.md`).
- An API with no authorizer accepts unsigned POSTs from anywhere, so anyone can spend the account's Comprehend and Bedrock budget.
- If a helper's lookup mishandles a FAILED Personalize import, every rerun starts another full, billed import.
- Random job names make a repeated S3 event start a second, billed Transcribe job.
- An OCR job with no record of processed keys pays Textract for every image on every run, and a queue consumer that doesn't look up the record ID first pays again for each redelivery.
- A real-time endpoint left running after batch scoring bills every hour.

## Doc sources

- Comprehend: comprehend/latest/dg/guidelines-and-limits.html, trust-safety.html, APIReference/API_DetectPiiEntities.html, API_DetectToxicContent.html
- Rekognition: rekognition/latest/dg/limits.html, APIReference/API_ModerationLabel.html, CLI `detect-moderation-labels`, `StartContentModeration` NotificationChannel
- Textract: textract/latest/dg/limits-document.html, api-async.html, api-async-roles.html, queryresponse.html, how-it-works-kvp.html, how-it-works-selectables.html, invoices-receipts.html, supported-languages.html, APIReference/API_HumanLoopConfig.html
- Transcribe: general/latest/gr/transcribe.html, transcribe/latest/dg/job-queueing.html, monitoring-events.html, getting-started-sdk.html, pii-redaction-output.html, call-analytics.html, tca-output-batch.html, APIReference/API_StartTranscriptionJob.html; Transcribe FAQ (streaming length)
- Polly: polly/latest/dg/limits.html, `TextLengthExceededException`, `StartSpeechSynthesisTask` input
- Translate: translate/latest/dg/what-is-limits.html
- Personalize: personalize/latest/dg/readiness-checklist.html, interactions-datasets.html, data-prep-ds-group.html, creating-recommenders.html, campaigns.html, item-recommendation-filter-examples.html
- Kendra: kendra/latest/dg/hiw-index-types.html, what-is-kendra.html; bedrock/latest/userguide/knowledge-base-build-kendra-genai-index.html
- Lex: lexv2/latest/dg/built-in-intent-qna.html, assisted-slot.html, lambda.html, paths-code-hook.html, quotas.html, context-mgmt-active-context.html, context-mgmt-default.html, context-mgmt-session-attribs.html, monitoring-obfuscate.html, APIReference/API_ObfuscationSetting.html, API_OutputContext.html
- S3 and SQS: AmazonS3/latest/userguide/notification-content-structure.html; AWSSimpleQueueService/latest/SQSDeveloperGuide/best-practices-processing-messages-timely-manner.html
- DynamoDB: amazondynamodb/latest/developerguide/WorkingWithItems.html (PutItem replaces the item)
- Skill: `aws-core:aws-messaging-and-streaming` (confused-deputy conditions)
