# Serverless front ends, write APIs and waits

Contents: the usual shape, hardening list, request and response contract, CORS and gateway responses, who can call it, Cognito user pools and triggers, logs and alarms, timeouts and size limits, static site and CloudFront, API Gateway stage cache, API Gateway service integrations, queues, streams and workflows, S3 event triggers, DynamoDB behind an API, APIs that replace the whole document, long-running operations, containers behind an ALB, doc sources. Private networking, endpoints and Transit Gateway are in `network-and-iam.md`, WAF rules in `security-and-compliance.md`, and ECS and EKS in `containers-and-compute.md`.

## The usual shape

CloudFront and S3 page, then API Gateway (REST, Lambda proxy), then Lambda, then Bedrock or a table. The same gaps come up in almost every build of it.

`scripts/summarize_api.py` is a working handler for this shape: input checks, one Converse call, CORS on every response, and 200/400/429/500/502 status codes. It maps every model failure other than throttling to 502. Add 503 and 504 cases from `models-and-prompts.md` if callers need to tell them apart.

```python
import json, os

def response(status: int, payload: dict) -> dict:
    # Proxy integration: the Lambda must send the CORS headers itself, errors included.
    headers = {"Content-Type": "application/json"}
    origin = os.environ.get("ALLOW_ORIGIN", "").strip()   # your site, never "*"
    if origin:   # unset: no CORS headers, so other origins can't read replies (fails closed)
        headers.update({"Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Headers": "Content-Type,Authorization",
                        "Access-Control-Allow-Methods": "OPTIONS,POST"})
    return {"statusCode": status, "headers": headers, "body": json.dumps(payload)}  # an object, not json.dumps(str)
```

## Hardening list

Check each item when you build or review one of these apps:

1. Every method except OPTIONS uses an authorizer. Browsers send the preflight without the `Authorization` header, so an authorizer on OPTIONS breaks CORS. A Cognito authorizer that exists but isn't attached leaves every method at `AuthorizationType: NONE`.
2. CORS allows your origin only. OPTIONS gets a response, from the Lambda or a mock integration. API Gateway's own 4XX and 5XX gateway responses carry the CORS headers too.
3. Bad input gets a 400 before any model call. Throttling gets 429 or 503, and an unusable model reply gets 502. Never send an error with HTTP 200, a bare 500, or a double-encoded body.
4. Logs hold metadata only (status, latency, error code, token counts). No prompts, rows, PII or caller IPs. Log groups have a retention period. API Gateway data tracing is off. Lambda's default log format is plain text; level filtering needs `LoggingConfig` with `LogFormat=JSON` and an `ApplicationLogLevel`. In text format, set the Python logger's level yourself, or INFO lines can be missing.
5. The Lambda timeout sits just above the call budget, which itself stays under the API's integration timeout. That is 29 s by default for REST APIs. Regional and private REST APIs can raise it with a quota increase, which can lower the account throttle quota; edge-optimized APIs can't, and HTTP APIs stop at 30 s. A function timeout of several minutes lets a stuck call run and bill long after the gateway has given up.
6. The server caps input size and chooses `maxTokens`.
7. The role allows only the models, tables and keys the function uses.
8. The page escapes model output, and CDN scripts have SRI hashes.
9. S3 behind CloudFront uses OAC rather than OAI. Invalidate `/*` after each upload.
10. Secrets come from Secrets Manager, not plain env vars.
11. Stage and method throttling, and usage plans with API keys (REST APIs), turn excess traffic into 429s before it costs model calls. Usage-plan throttles and quotas are best effort, so don't rely on them for cost control. Public REST APIs sit behind WAF.
12. Alarms on Lambda Errors, Throttles, Duration p99 and ConcurrentExecutions. X-Ray tracing on. Async invocations have a DLQ or on-failure destination.

`scripts/apigw_rest_audit.py` checks items 1, 2 (partly), 4 and 11 on a REST API export and its stage, offline or live.

## Request and response contract

| Case | Status | Body |
|---|---|---|
| Bad JSON, a JSON array, or missing, blank or oversized input | 400 | The reason; no model call |
| A setting missing or still a placeholder | 500 | Names the setting, not its value |
| Record not found, or not the caller's | 404 | A generic message, so existence doesn't leak |
| Throttled or busy model | 429 or 503 | "Busy, try again shortly" |
| Model timed out | 503 or 504 | A generic message |
| Model or dependency failed, or the reply is empty or unparseable | 502 | A generic message |
| Reply cut off | 200 | The text, plus `truncated: true` or the stop reason |
| Guardrail blocked | 200 | `{"output": ..., "blocked": true}` |

- Serialise the body once, from a dict. `json.dumps(answer_string)` makes the page show the raw quoted text with `\n` escapes. A proxy result that isn't the `{statusCode, headers, body}` shape (`None`, or a body that isn't a string) gets a 502 from API Gateway.
- Catch every exception in the handler. An unhandled error reaches the page as a bare 500 with `{"message": "Internal server error"}` and no hint of the cause.
- An error that still returns 200 is worse. A missing function name came back as 200 with `{"error": "name 'get_llm' is not defined"}`, so API metrics and the page both reported success. A credit lookup that answered 200 without the field its caller read crashed the caller with `KeyError`, which surfaced as a 502 two hops away.
- Answer OPTIONS before reading the body: a preflight that reaches the function has no body. Decode `isBase64Encoded` bodies or reject them with 400, and accept a body that a console test event passes already parsed.
- Probe an API with bad requests before you trust it. Four bad requests (bad JSON, an array, a blank field, an oversized one) find 200-on-error and crash defects in seconds. Send one good request too, because an API that answers 400 to everything passes a rejection-only probe.
- The page must check the status. A page that shows error JSON as if it were the answer, or writes failures only to the console, hides every outage. Read the reply with `response.json()`; stripping every `"` before `JSON.parse` breaks any JSON object:

```js
const r = await fetch(API_URL, {method: 'POST',
  headers: {'Content-Type': 'application/json', Authorization: idToken},
  body: JSON.stringify({inputs: text})});
const data = await r.json().catch(() => ({}));
if (!r.ok) { statusLine.textContent = data.error || `Request failed (${r.status})`; return; }
output.textContent = data.summary;                       // textContent: model text is never markup
if (data.stop_reason === 'max_tokens') statusLine.textContent = 'The answer was cut off.';
```

## CORS and gateway responses

- API Gateway answers some requests itself: authorizer denials, throttling 429s, integration timeouts, and 403 "Missing Authentication Token" for a path or method that doesn't exist. Without CORS headers on those gateway responses, the browser shows a CORS error and hides the real status (aws-core `api-gateway.md`).

```yaml
Default4xx:
  Type: AWS::ApiGateway::GatewayResponse
  Properties:
    RestApiId: !Ref Api
    ResponseType: DEFAULT_4XX          # add a DEFAULT_5XX resource the same way
    ResponseParameters:
      gatewayresponse.header.Access-Control-Allow-Origin: "'https://app.example.com'"
      gatewayresponse.header.Access-Control-Allow-Headers: "'Content-Type,Authorization'"
```

- The inner single quotes mark static values. Redeploy the stage after any CORS change (aws-core `api-gateway.md`). Nothing changes for callers until the next deployment.
- With a Lambda proxy integration the function sends the CORS headers on GET and POST replies. The console's Enable CORS only adds the OPTIONS mock and the gateway response headers; on proxy methods it also reports "Invalid Response status code", which is harmless, because there are no integration responses to map.
- `Access-Control-Allow-Origin` takes one origin, not a list, and `*` doesn't work for requests with credentials (aws-core `api-gateway.md`).
- Binary media types set to `*/*` break OPTIONS with a 502 (aws-core `api-gateway.md`).
- With `ALLOW_ORIGIN` unset, the bundled handlers send no CORS headers, which blocks a page on another origin. Set it for any page served from CloudFront or Amplify.
- A raw `AWS::ApiGateway::RestApi` needs, per path, an OPTIONS mock, a POST method, a Lambda permission and a shared deployment. A SAM `AWS::Serverless::Api` with `Events: Api` on each function produces the same in far less YAML.

## Who can call it

Authorization is set per method, and one open method next to a protected one defeats it. An open `GET /items` beside an IAM-protected `GET /items/{id}`, both served by the same function, returns the whole table to any browser. `scripts/apigw_rest_audit.py` flags that pair as `auth.inconsistent`, and an open or API-key-only write as HIGH:

```bash
aws apigateway get-export --rest-api-id ID --stage-name v1 --export-type oas30 --parameters extensions=apigateway oas.json
aws apigateway get-stage --rest-api-id ID --stage-name v1 > stage.json
python scripts/apigw_rest_audit.py --export oas.json --stage stage.json --allow-public 'GET /health'
```

```yaml
# On every method except OPTIONS:
AuthorizationType: COGNITO_USER_POOLS
AuthorizerId: !Ref ApiCognitoAuthorizer
```

```python
claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}
user_id = claims.get("sub")   # None: no sign-in, so answer generically or return 401
```

- Authentication isn't data authorization. Any principal allowed `execute-api:Invoke` on `GET /items/{id}` reads any ID, and any signed-in Cognito user can pass another customer's ID in the path. Map the caller (IAM `userArn`, Cognito `sub`) to the records it may read, check it on every request, and answer 404 otherwise. `financial-services.md` has the ownership rule for account data.
- Take the caller and their profile from the authorizer's claims, never from the body or a hard-coded record. Users can change their own attributes, custom ones included, unless the app client's write attributes leave them out, so a `custom:customer_id` claim proves nothing until users can't write it. Set it with `AdminUpdateUserAttributes`, or map the immutable `sub` server-side.
- A Cognito user pool authorizer with no OAuth scopes on the method accepts the ID token. Once the method has authorization scopes, it needs an access token with one of them. In testing, the authorizer also accepted the token with a `Bearer ` prefix.
- AWS_IAM admits any principal in the account whose policy allows `execute-api:Invoke` on the method, admins included: in the same account, an Allow in either the IAM policy or the resource policy is enough. A resource policy that only allows one role doesn't stop the others. To pin a service-to-service route to one role, add a resource-policy Deny for every other principal (`ArnNotEquals` on `aws:PrincipalArn`). Cross-account calls need both policies to allow. Scope callers' policies to `arn:aws:execute-api:REGION:111122223333:API_ID/STAGE/VERB/path/*`; the managed `AmazonAPIGatewayInvokeFullAccess` allows Invoke on every API in the account.
- An unsigned call to an AWS_IAM method gets 403 "Missing Authentication Token", the same gateway response as a wrong path or method, so on its own it proves nothing. A signed call by a principal without permission gets 403 "... is not authorized to perform: execute-api:Invoke". A Cognito-protected method without a token gets 401.
- In testing, the console Test tab and `aws apigateway test-invoke-method` returned 200 from an AWS_IAM method for a caller with no `execute-api:Invoke` grant: so a Test-tab success says nothing about the method's authorization. Only a real request to the invoke URL (SigV4-signed for IAM, `curl --aws-sigv4 "aws:amz:REGION:execute-api"` or botocore `SigV4Auth`) tests it.
- A sign-in page in front of the API isn't an API control. An API whose page needs Cognito but whose method is `NONE` lets anyone with the URL send email, SMS or calls through it.
- An open model endpoint is a free model on your bill: authorization NONE, no API key, no WAF and the default stage limit of 10,000 requests per second. A quiz API that answers a request about pasta is the same gap. Fix the task on the server (system prompt, allow-listed models, capped `maxTokens` and input), and name the route for what it does: a `/summarize` route that takes any prompt is a general model proxy.
- Don't use API keys for authentication or authorization. A key that is valid for one API in a usage plan reaches every API in that plan. Use them to meter clients, behind IAM, Cognito or a Lambda authorizer.
- For partners, use per-partner IAM roles, or mutual TLS on a custom domain with `disableExecuteApiEndpoint` set, so nobody can bypass the custom domain through the default endpoint.
- Cap what one function can spend at once with reserved concurrency (`aws lambda put-function-concurrency --function-name FUNCTION --reserved-concurrent-executions 5`), because one request can cost two model calls when the handler retries.
- Regional and edge-optimized REST APIs default to `TLS_1_0`, and an API can't be updated from `TLS_1_0` to `TLS_1_2`. Move it to an enhanced policy instead (names start with `SecurityPolicy_`; `SecurityPolicy_TLS13_1_2_2021_06` keeps TLS 1.2 clients, `SecurityPolicy_TLS13_1_3_2025_09` accepts TLS 1.3 only). Set it with `endpointAccessMode` BASIC, check `$context.tlsVersion` in the access logs, then switch to STRICT and redeploy. Each change takes about 15 minutes; going from STRICT back to BASIC leaves the endpoint unavailable for about 15 minutes, and you can't change the endpoint type while STRICT is on. Going back to a legacy policy needs the endpoint access mode unset (`""`). HTTP and WebSocket APIs support TLS 1.2 only.
- Generate secret values and store them as JSON. A secret that starts with the user pool client ID, which is public in the page's script, and is written as `str(dict)` protects nothing.
- A function role that can rewrite its own code (`lambda:UpdateFunctionCode`) and call any Bedrock model and any SageMaker endpoint is a common default. A role for one model needs little more than this, plus writing its own logs. For a cross-Region profile, see `network-and-iam.md`.

```json
{"Effect": "Allow", "Action": "bedrock:InvokeModel",
 "Resource": "arn:aws:bedrock:REGION::foundation-model/amazon.nova-pro-v1:0"}
```

## Cognito user pools and triggers

- A Pre sign-up trigger that sets `autoConfirmUser`, `autoVerifyEmail` and `autoVerifyPhone` for every sign-up lets anyone register an address they don't own. With email as a sign-in alias it is an account-takeover primitive: auto-verifying moves an existing user's email alias to the new user and marks the old user's email unverified. `scripts/presignup_allowlist.py` allow-lists domains, never auto-verifies self sign-ups, auto-confirms only when told to, and refuses federated sign-ups unless you trust the IdP's email claim:

```bash
python scripts/presignup_allowlist.py --domains "example.com,.partner.example" ann@example.com eve@evil.example
```

- Pre sign-up runs on `SignUp`, on a federated user's first sign-in and on `AdminCreateUser` (where it ignores all three response flags), not when a user later changes `email`. Remove `email` from the app client's write attributes, or re-check it in another trigger.
- `UpdateUserPool` and `UpdateUserPoolClient` reset every setting you leave out to its default. Start from the describe output; the console merges for you.
- Browser (SPA) clients have no secret and need only `ALLOW_USER_SRP_AUTH` and `ALLOW_REFRESH_TOKEN_AUTH`. Keep admin and password flows on server-side clients, turn token revocation on, and set `PreventUserExistenceErrors` to ENABLED; the API's default is LEGACY.
- Callback URLs must match the app's redirect exactly and use HTTPS, except `http://localhost`, `http://127.0.0.1` and `http://[::1]` for testing. App schemes such as `myapp://` are allowed, fragments aren't. Replace any placeholder callback the console wizard fills in.
- In testing, the console's new app client page for a traditional web app stored the client secret in Secrets Manager by default, so `describe-user-pool-client` returned `ClientSecretArn` instead of `ClientSecret`, and scripts that read the secret wrote `None`. Check for that without printing the secret.
- The domain's `ManagedLoginVersion` 1 is the classic hosted UI, and 2 is managed login, which needs a feature plan other than Lite and a branding style.
- Users can change their own password with the SDK (`changePassword(old, new)` after SRP sign-in, with their own access token); admin rights aren't needed.

## Logs and alarms

- What leaks when a handler logs the whole event: source IP, `X-Forwarded-For`, user agent, origin and the raw prompt. Personas, customer rows, captions with phone numbers, transcripts and presigned URLs with `X-Amz-Security-Token` turn up the same way, in log groups that never expire.
- Keep botocore's logger at INFO or above. At DEBUG it logs request bodies, prompts included.
- One metadata line per call is enough to debug with, for example:

```text
quiz faq=sample questions=4 attempts=1 stop_reason=end_turn input_tokens=600 output_tokens=320
```

```bash
aws apigateway update-stage --rest-api-id API_ID --stage-name prod \
  --patch-operations 'op=replace,path=/*/*/logging/dataTrace,value=false'
aws logs put-retention-policy --log-group-name /aws/lambda/FUNCTION --retention-in-days 30
aws lambda update-function-configuration --function-name FUNCTION \
  --logging-config LogFormat=JSON,ApplicationLogLevel=INFO
```

- The third command turns on JSON logs with level filtering (Lambda developer guide). Sending only `--logging-config` leaves the env vars alone; the full replace applies when you send `Environment`.
- Data tracing writes full request and response bodies, balances and PII included, to CloudWatch. Turn it on only while debugging. Access logs give a per-request audit trail without bodies; they need the account's CloudWatch Logs role set once per Region (`aws apigateway update-account --patch-operations op=replace,path=/cloudwatchRoleArn,value=ROLE_ARN`).
- Alarm on a rate for silent failures. A count fires falsely as traffic grows and misses incidents in quiet hours. For example, `100 * FILL(m1, 0) / m2 > 10` over 5 minutes, from two metric filters: bad turns and all turns.
- An error returned with HTTP 200 never reaches a 5XX alarm, which is one more reason to return real codes.

## Timeouts and size limits

| Limit | Value | Source |
|---|---|---|
| REST API integration timeout | 29 s by default; Regional and private APIs can go higher by quota increase | aws-core `api-gateway.md` |
| HTTP API integration timeout | 30 s, fixed | aws-core `api-gateway.md` |
| API Gateway payload | 10 MB | aws-core `api-gateway.md` |
| Lambda synchronous request and response | 6 MB each | aws-core `lambda.md` |
| Lambda env vars | 4 KB in total | aws-core `lambda.md` |
| Account throttle per Region | 10,000 requests per second, burst 5,000, shared by REST, HTTP and WebSocket APIs; 2,500 and 1,250 in some newer Regions | API Gateway quotas |

- Set the Lambda timeout from the call budget plus a few seconds, and the SDK timeouts below it, so a slow call fails with a named error instead of a generic timeout (aws-core `production.md`). For example, 56 s of calls fit inside a 60 s function timeout.
- Count the cold start. With LangChain loaded, a function took about 1.3 s to start; keep a few seconds of the 29 s for the cold start and the handler.
- Work that can't finish in time belongs in a job: return an ID and let the page poll, or use Step Functions. Capping a quiz at 6 questions is the same trade. For token streaming, REST APIs support response streaming through a proxy integration and HTTP APIs don't (aws-core `api-gateway.md`).

## Static site and CloudFront

- An S3 website endpoint serves HTTP only. Put CloudFront in front for HTTPS.
- The website endpoint needs public read, which takes two settings: Block Public Access must allow public policies, and the bucket policy must grant `s3:GetObject` on `bucket/*`. That makes every object public, so keep private data out of that bucket. Behind CloudFront with OAC, the bucket can stay private.
- The index document is a suffix that applies in every folder: `docs/` serves `docs/waves.html` too.
- S3 has no rename. Copy to the new key, switch the website config, then delete the old key, so the root page never returns 404 in between. With versioning off, the delete is permanent.
- With the CachingOptimized policy, CloudFront can serve an old `index.html` until it expires. A `/*` invalidation completes within a couple of minutes. A wildcard path counts as one invalidation path, and the first 1,000 paths each month are free (CloudFront developer guide).
- Before the first upload, the distribution returns S3's `NoSuchKey` XML for the default root object.
- Check the API URL in the page before you upload it. A stage URL without its route is accepted and fails only in the browser.
- Pin CDN scripts by hash, and render model text as text. A table that shows model output without `DataTable.render.text()` renders stored tokens such as `<pad>` and `</s>` as markup.

```html
<script src="https://cdn.example.com/lib/1.2.3/lib.min.js"
        integrity="sha384-HASH_OF_THAT_EXACT_FILE" crossorigin="anonymous"></script>
```

- Amplify Hosting can deploy a built site from a zip, with no Git repository. The `zipUploadUrl` is presigned, so keep it out of notes and logs:

```bash
DEPLOY=$(aws amplify create-deployment --app-id "$APP_ID" --branch-name main)
JOB_ID=$(jq -r .jobId <<<"$DEPLOY"); URL=$(jq -r .zipUploadUrl <<<"$DEPLOY")
(cd dist && zip -qr /tmp/site.zip .) && curl -sT /tmp/site.zip "$URL"
aws amplify start-deployment --app-id "$APP_ID" --branch-name main --job-id "$JOB_ID"
```

Cache behaviors:

- Path patterns are tried in order and the first match wins. `*` matches any run of characters and `?` exactly one; matching is case-sensitive and the leading `/` is optional. A pattern with no wildcard matches only that path: `/images` serves `/images` itself, and `/images/logo.png` falls through to the default behavior. Use `/images/*` for a folder.
- Default TTL applies only when the origin sends no `Cache-Control` max-age or `Expires`. Max TTL caps what the origin asks for. Min TTL above 0 caches objects even when the origin says `no-cache`, `no-store` or `private`. Without an explicit value, Default TTL is 86400 s and Max TTL 31536000 s. The console's legacy settings refused a Default above Max in testing, so "Max 120" means Default 120 or less. AWS recommends cache policies over legacy cache settings.
- `scripts/cf_behavior_check.py` shows which behavior serves a path, lints the list (literal and shadowed patterns, TTL order, Min TTL overrides) and builds a behavior or cache policy:

```bash
aws cloudfront get-distribution-config --id DIST_ID > dist.json
python scripts/cf_behavior_check.py match dist.json images images/logo.png
python scripts/cf_behavior_check.py lint dist.json
python scripts/cf_behavior_check.py build --pattern 'images/*' --origin-id ORIGIN --default 120 --max 120
```

- Git Bash rewrites an argument that starts with `/` into a Windows path (`/images` becomes `C:/Program Files/Git/images`). Drop the leading `/` or set `MSYS_NO_PATHCONV=1`.
- Signed URLs protect nothing unless the behavior restricts viewer access with a trusted key group. A URL "signed" with an expired date and an EC2 key-pair ID on an unrestricted behavior is a plain public link.
- Switching an origin from OAC to a legacy OAI leaves the OAC statement in the bucket policy. Use one mechanism (OAC) and review the policy after each change.
- In testing, the new CloudFront console opened with a plan step whose default changed between accounts, one of them a monthly flat-rate tier. Pick pay-as-you-go unless you mean to subscribe.
- A single-page app behind CloudFront needs custom error responses for 403 and 404 that return `/index.html` with 200, so deep links such as `/tickets/123` load. An ALB origin with only an HTTP listener needs the origin protocol policy HTTP only; restrict the ALB to CloudFront as in `network-and-iam.md`.

## API Gateway stage cache

- Every request parameter that changes the answer must be a cache key. With an undeclared path parameter, every ID got the same cached answer with HTTP 200 in testing. Test with two IDs inside one TTL.
- Only GET is cached by default. The TTL defaults to 300 s, the maximum is 3600 s, and 0 turns caching off. Responses over 1,048,576 bytes aren't cached. Encrypt the cache data.
- The cache is billed hourly by size (0.5 GB is the smallest) and isn't in the Free Tier. Creating it takes a few minutes.
- A client's `Cache-Control: max-age=0` invalidates the entry unless you require `execute-api:InvalidateCache`; set unauthorized invalidation requests to FAIL_WITH_403.

## API Gateway service integrations

A REST API can write straight to SQS with an AWS service integration (`type: aws`, a credentials role with `sqs:SendMessage`). The body is form-encoded, so a raw `$input.body` truncates at `&`, turns `+` into a space and breaks on `%`:

```yaml
x-amazon-apigateway-integration:
  type: aws
  credentials: !GetAtt ApiQueueRole.Arn
  httpMethod: POST
  uri: !Sub "arn:aws:apigateway:${AWS::Region}:sqs:path/${AWS::AccountId}/${NoticeQueue.QueueName}"
  requestParameters:
    integration.request.header.Content-Type: "'application/x-www-form-urlencoded'"
  requestTemplates:
    application/json: "Action=SendMessage&MessageBody=$util.urlEncode($input.body)"
  responses:
    '4\d{2}': {statusCode: "400"}     # without it, SQS errors come back as 200
    default: {statusCode: "200"}
```

- A non-proxy integration that maps every response to `default: 200` reports SQS errors as success.
- Request validators check a body only against a request model for its content type; with no matching content type, nothing is validated (a `$default` model covers all types). A validator with `validateRequestBody` and no model checks nothing, and the default `Empty` model checks almost nothing. Parameter validation only checks that the parameters are present.

## Queues, streams and workflows

`scripts/sam_lint.py` reads a SAM template, its state machines and its Python handlers, and reports the defects below that deploy cleanly and break later:

```bash
python scripts/sam_lint.py backend/template.yaml --simulate neutral_score=0.77
```

- An SQS-triggered handler that reads `event["Records"][0]` with BatchSize above 1 (the default is 10) deletes the rest of the batch unprocessed. Loop over every record, return `batchItemFailures`, and set `FunctionResponseTypes: [ReportBatchItemFailures]`:

```python
def lambda_handler(event, context):
    failures = []
    for rec in event["Records"]:
        try:
            sfn.start_execution(stateMachineArn=SM_ARN, name=rec["messageId"], input=rec["body"])
        except sfn.exceptions.ExecutionAlreadyExists:
            pass                                     # a redelivery: already started
        except Exception:
            failures.append({"itemIdentifier": rec["messageId"]})
    return {"batchItemFailures": failures}
```

- Naming the Standard workflow execution after the message ID makes a redelivered message a no-op. Give the queue a DLQ (`RedrivePolicy`).
- Event source mappings invoke the function synchronously, so Lambda's asynchronous destinations never fire for an SQS trigger, and on-failure destinations on mappings exist only for Kinesis, DynamoDB and Kafka sources. For SQS, failed messages go to the queue's own DLQ. Route success outcomes in code, and pick SNS or SQS from the ARN's service field. A batch size above 10 needs `MaximumBatchingWindowInSeconds` of at least 1.
- An EventBridge rule can deliver to SQS, SNS or Lambda through the target's resource policy or through an IAM role on the target (`RoleArn` with `sqs:SendMessage` on the queue). Either works; pick one and check the rule is enabled, since a disabled rule matches nothing. Give the queue a DLQ with `RedrivePolicy` (`maxReceiveCount` 3, say) so poison messages stop retrying.
- A topic with no subscription accepts every publish and delivers to no one. "Notify the reviewer" needs a subscription.
- A Task state with no `Catch` fails the whole execution on one send error, with no fallback and no alert.
- A threshold kept in two places drifts. A Lambda that sets `valid = score >= 0.5` and a Choice state that compares `score` against 0.5 again take different branches once one of them changes. Let the Choice test the Lambda's boolean, or pass one value to both. `sam_lint.py` reports the pair as `threshold.duplicated`, and as `threshold.drift` once the numbers differ.
- Console edits drift from IaC. Environment variables set in the console are reset to the template defaults by the next `sam deploy`. Put such values in SSM Parameter Store and pass them as template parameters.
- `DefinitionSubstitutions` resolve `${FunctionArn}` placeholders in the ASL file at deploy time.
- SES in the sandbox (per Region) sends only to verified addresses or the mailbox simulator, at most 200 messages a day and 1 a second. The sender must be verified in or out of the sandbox; an unverified one fails with `MessageRejected` ("Email address is not verified"). Escape user text before you put it into HTML email or SSML.
- Amazon Pinpoint reached end of support on 2026-10-30; its engagement features are gone, and only existing customers keep sending SMS, voice and email through it. New SMS and voice code uses AWS End User Messaging (`pinpoint-sms-voice-v2` `SendTextMessage` and `SendVoiceMessage`), and email uses SES. A US long code sends voice only; 10DLC, toll-free and short codes need registration before SMS.
- A sentiment gate isn't a content policy: an enthusiastic, legitimate notice scores low "neutral" and is held, while a calm phishing text passes. Use an approval step (`waitForTaskToken`) or a classifier.
- Kinesis triggers: `TRIM_HORIZON` reads every retained record and `LATEST` only new ones, and `LATEST` can miss records while the mapping is created or updated. With the defaults (`MaximumRetryAttempts` and `MaximumRecordAgeInSeconds` of -1), one bad record blocks its shard until the record expires. With a retry limit set, Lambda discards the batch when retries run out (to an on-failure destination if set), so create the mapping disabled while the function is still broken; otherwise the old records are skipped for good.
- Point integrations and triggers at an alias ARN (`function:live`) so moving the alias reaches the app, and grant the invoke permission on that qualified ARN.
- A function that reads its model ID from SSM on every invoke picks up a parameter fix without a redeploy. Test each published version from its own page before you move an alias to it; version descriptions and docstrings can be wrong.
- Keep per-request data out of module scope. A module-level list that each invocation appends to carries rows into the next invocation in the same warm environment, which duplicates output. Module scope is for clients only.
- Read required settings with `os.environ["NAME"]`, so a missing one fails at cold start with KeyError, instead of `.get()` returning None and failing later in string handling.
- Don't download data at cold start (`nltk.download(...)` into /tmp): it needs internet egress, adds start time and pulls code at runtime. Package it in a layer, or use a small built-in list.

## S3 event triggers

- `PutBucketNotificationConfiguration` replaces the whole configuration; the console merges for you. Read, merge and write, or a script silently deletes the other rules.
- S3 rejects two rules (Lambda, SQS or SNS, any mix) whose event types, prefixes and suffixes all overlap. Prefixes overlap when one starts the other, the empty prefix included, and suffixes when one ends the other. A `.json` rule under `analysis/` can sit next to a `.txt` rule with no prefix; a `.json` rule with no prefix can't.
- S3 needs `lambda:InvokeFunction` on each target, with `SourceArn` and `SourceAccount`. The console adds it. S3 checks the destinations when you save the configuration, and in testing the API failed with "Unable to validate the following destination configurations" until the permission existed.
- `s3:ObjectCreated:Put` misses multipart uploads (`CompleteMultipartUpload`) and copies. Use `s3:ObjectCreated:*` unless you mean to exclude them.
- A function that writes into a bucket whose rule matches its own output triggers itself again and again. Lambda's recursive loop detection, on by default, stops a chain after about 16 invocations for loops through S3, SQS, SNS and EventBridge custom buses (with a recent SDK), but the invocations before that are billed, loops through other services (DynamoDB, say) aren't caught, and `put-function-recursion-config --recursive-loop Allow` turns it off per function. Keep each stage's output under a prefix its own rule doesn't match, and prefix-scope every rule, or another job's `.txt` files run your function too.
- Keys in events are URL-encoded (`+` for spaces, `%2F`); decode them with `unquote_plus`, and loop over every record. Transcribe and other S3-triggered starts are in `rag-and-vectors.md` and `ai-services.md`.
- Start a Glue crawler from an event only if a run can't already be going: a second start during a run fails with `CrawlerRunningException`, and that crawl is lost. When the schema is stable, Athena reads new files without a crawl (`data-platform.md`).
- `scripts/s3_event_wiring.py` lists a bucket's rules with overlaps and notes, adds one rule by read-merge-write with the invoke permission, and traces an object through a pipeline spec offline to find loops:

```bash
python scripts/s3_event_wiring.py show --bucket example-bucket
python scripts/s3_event_wiring.py add --bucket example-bucket --id start_crawler \
  --function-arn arn:aws:lambda:us-east-1:111122223333:function:crawl --prefix analysis/ --suffix .json   # --yes writes
python scripts/s3_event_wiring.py trace --spec pipeline.json --bucket example-audio-in --key call.mp3
```

## DynamoDB behind an API

- The boto3 resource layer returns numbers as `Decimal` (boto3 DynamoDB docs), which `json.dumps` rejects. Encode on output (`default=str`, or int and float by value). Storing money as strings to avoid it loses numeric comparisons and `ADD`; keep `N`, or integer minor units.
- A row added by hand must match what the code reads. A score stored as N where the code reads `item["score"]["S"]` raises KeyError, and the API answers 502. A sort key holding a shared sentinel (`end_date = "null"`) stored as `"NULL"` is saved and never found. `scripts/ddb_item_check.py` compares a new item with the key schema and a scan sample before you write it, and builds a put-item with a condition:

```bash
aws dynamodb describe-table --table-name T > table.json
aws dynamodb scan --table-name T --max-items 50 > items.json
python scripts/ddb_item_check.py build new.json --table table.json --items items.json > item.json
```

- `uuid` and many other attribute names are reserved words; refer to them through `#placeholders` in expressions.
- Money updates: one `TransactWriteItems` for the balance and the ledger row, `UpdateItem` with `ADD` and a condition such as `balance >= :amt`, input validation (a negative deposit is a withdrawal), and an idempotency key. A read-modify-write without conditions loses concurrent updates.
- Random small sort keys (`randint(0, 10000)`) collide and overwrite statement lines. Use time-ordered unique IDs (ULID, KSUID) and `attribute_not_exists` on the put.
- A single-item read is one `GetItem` on the key. A Scan with a filter, a Scan "to tally" next to the GetItem, or `Scan(Limit=1)` reads far more than it returns. To list by status, newest first, add a GSI with `status` as partition key and an ISO-8601 `lastEventAt` as sort key (ISO strings sort in time order), then `Query` with `ScanIndexForward=False`. Start the GSI early: the backfill takes minutes.
- A plans table read with `Scan` and a filter on a `'null'` string reads the whole table on every request. Query a GSI on a status attribute instead.
- Agent memory and checkpoints in DynamoDB are in `data-for-agents.md` (`dynamodb_state.py`).

## APIs that replace the whole document

These calls replace everything you don't send. Read, merge, write, then wait:

| API | Trap |
|---|---|
| S3 `PutBucketPolicy`, `PutBucketWebsite`, `PutBucketNotificationConfiguration` | Replaces the whole policy, website or notification config |
| Lambda `UpdateFunctionConfiguration` | Replaces every env var. Pass `RevisionId`, then use the `function_updated` waiter |
| Cognito `UpdateUserPool`, `UpdateUserPoolClient` | Resets omitted settings to their defaults |
| Bedrock `update_guardrail` | Replaces every policy (see `guardrails.md`) |
| AgentCore `update_gateway_target` | Drops optional settings you leave out |
| CloudFront `UpdateDistribution` | Takes the whole `DistributionConfig` with the `ETag` from the get as `IfMatch` |
| ECS `register_task_definition` | Rejects describe-only fields (`taskDefinitionArn`, `revision`, `status`, `requiresAttributes`, `compatibilities`, `registeredAt` and others). A changed `environment` value needs a new revision and `update_service(forceNewDeployment=True)` |

The Lambda, S3 notification and Cognito docs state the full replace. For the others, the request takes the whole document and settings were seen to disappear, but the docs don't spell it out.

- For the ECS case, `scripts/ecs_taskdef.py revise` turns describe-task-definition output into a register payload with the env vars changed; then `update_service(taskDefinition=new_arn, forceNewDeployment=True)`. Values from `environmentFiles` or `secrets` need only a forced new deployment, without a new revision. `describe_task_definition` returns tags only with `include=["TAGS"]`.
- For S3 website config, keep `ErrorDocument` and `RoutingRules` from `get_bucket_website` when you change the index document.
- If a Lambda config read returns `Environment.Error` and no `Variables`, Lambda couldn't decrypt them. Stop there: merging into an empty map would delete them all.
- Swap a function's execution role with `update_function_configuration(Role=...)`; that leaves the env vars alone because `Environment` isn't sent.

## Long-running operations

"Created" and "Running" don't mean ready. Every wait needs a condition, a timeout and a failure exit:

| Operation | Ready when |
|---|---|
| EC2 user data | Your app answers. "Running" comes before user data finishes, and console status checks lag behind. Use `systemctl enable --now` so the service survives a reboot |
| Glue crawler | State READY and `LastCrawl.StartTime` later than your start; then check `LastCrawl.Status` |
| Lambda code update | `CodeSha256` matches your zip and `LastUpdateStatus` is Successful |
| Guardrail update | READY with `updatedAt` at least your update's |
| Personalize import or training | Status ACTIVE; imports took about 300 s regardless of size |
| KB ingestion | The job is COMPLETE, or a real Retrieve returns your documents |
| SageMaker endpoint | `DescribeEndpoint` returns InService. CreateEndpoint has no `.sync` |
| ECS service update | `services_stable` waiter; a new task registered about 90 s after the update |
| CloudFront update or API cache | Distribution `Deployed`; the stage cache cluster leaves "Create in progress" after a few minutes |

Use `scripts/asl_lint.py` on Step Functions definitions. It flags poll loops without `TimeoutSeconds` and CreateEndpoint with no wait after it. `training-and-pipelines.md` has a definition that passes.

`update_function_code` returns while the update is still `InProgress`, so a test straight after it can run the old code. Prove which package is live:

```python
import base64, hashlib, io, zipfile
from pathlib import Path

source = Path("lambda_function.py").read_bytes()    # bytes: Windows newline conversion can't change the hash
compile(source, "lambda_function.py", "exec")        # a syntax error stops here, before the upload
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    info = zipfile.ZipInfo("lambda_function.py", date_time=(2020, 1, 1, 0, 0, 0))   # fixed time: same bytes, same hash
    info.external_attr = 0o644 << 16
    z.writestr(info, source)
package = buf.getvalue()
out = lam.update_function_code(FunctionName=name, ZipFile=package)
assert out["CodeSha256"] == base64.b64encode(hashlib.sha256(package).digest()).decode()
lam.get_waiter("function_updated").wait(FunctionName=name)
```

- The console's Code properties panel shows the same SHA-256, so a config-only change can be shown to leave the code alone.
- After the upload, check that the function's handler setting names a module in the package you sent. A deploy step that fails on that check runs after the old code is already replaced, so recovery means deploying a matching file.

## Containers behind an ALB

- Health check defaults for instance and IP targets are a 30 s interval, a 5 s timeout, healthy threshold 5 and unhealthy threshold 2. A dead target is out in about 1 minute. A new target needs one passing check, and the healthy threshold applies when an unhealthy target recovers (150 s by default). Looser settings can take 5 minutes to notice a dead task. Set them on purpose, and set `healthCheckGracePeriodSeconds` on the service for slow starters.
- A wrong health check path makes ECS replace tasks forever, because unhealthy tasks are drained and restarted. Fix the path first.
- Fargate tasks in private subnets need the `logs` endpoint (plus ECR endpoints and the S3 gateway to pull images, and Secrets Manager or SSM endpoints for secrets). The task security group must allow traffic from the ALB's security group.
- A task in a public subnet with no NAT gateway or ECR endpoints needs a public IP to pull its image.
- Use separate task and execution roles, send container logs to CloudWatch, and pin the base image rather than `:latest`. A full `python:3.9` image, past end of life, came to 545.6 MB after a 3 min 6 s build while its Dockerfile comment claimed a slim base. Use a supported slim base, pin `requirements.txt`, and deploy by digest or version tag.
- The ECS console preselects private subnets and the default security group, and the Create service form can default to the default VPC with a public IP on. Check all three. It also pre-fills a generated service name and builds a CloudFormation stack for the service, ALB, listener and target group.
- Serve over HTTPS: an ACM certificate on a 443 listener, and Cognito or OIDC authentication on the listener.
- When the browser shows an error page for a plain-HTTP ALB, check with `curl` first. Apps that returned 200 still showed a Chrome warning or error page.

## Doc sources

- API Gateway: apigateway/latest/developerguide/apigateway-control-access-to-api.html, permissions.html, api-gateway-resource-policies-aws-condition-keys.html, apigateway-integrate-with-cognito.html, api-gateway-api-usage-plans.html, api-gateway-custom-domain-tls-version.html, rest-api-disable-default-endpoint.html, set-up-logging.html, api-gateway-method-request-validation.html, set-up-lambda-proxy-integrations.html, api-gateway-caching.html, limits.html, how-to-test-method.html, supported-gateway-response-types.html
- Lambda: lambda/latest/dg/with-sqs.html, services-sqs-errorhandling.html, with-kinesis.html, invocation-async-retain-records.html, configuration-aliases.html, configuration-envvars.html, monitoring-cloudwatchlogs-advanced.html
- Step Functions: step-functions/latest/apireference/API_StartExecution.html; SAM: serverless-application-model/latest/developerguide/sam-resource-statemachine.html; SES and End User Messaging: ses/latest/dg/request-production-access.html; pinpoint/latest/userguide/migrate.html; sms-voice/latest/userguide/what-is-service.html
- Cognito: cognito/latest/developerguide/user-pool-lambda-pre-sign-up.html, user-pool-settings-attributes.html, user-pool-settings-client-apps.html, cognito-user-pool-managing-errors.html, cognito-user-pools-managed-login.html; cognito-user-identity-pools/latest/APIReference/API_UpdateUserPool.html, API_UpdateUserPoolClient.html
- CloudFront: AmazonCloudFront/latest/DeveloperGuide/DownloadDistValuesCacheBehavior.html, Expiration.html, private-content-restricting-access-to-s3.html, PrivateContent.html, custom-error-pages.html
- S3: AmazonS3/latest/userguide/notification-how-to-filtering.html, notification-content-structure.html, how-to-enable-disable-notification-intro.html
- DynamoDB: amazondynamodb/latest/developerguide/ReservedWords.html, transaction-apis.html, GSI.html
