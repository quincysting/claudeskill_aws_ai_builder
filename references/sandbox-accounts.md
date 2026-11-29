# Working in a restricted or short-lived AWS account

Training and sandbox accounts often come with a limited role, console-only access, a teardown timer, and credentials that can be revoked without warning. These habits save work in them. They come from practice, not from the AWS docs; the service rules they touch are in the other references.

Contents: snapshot before anything tears down, plan the work, find out what your role can do, console editors and forms, working through a browser IDE, notebooks, snapshot tricks without the CLI, reading the provided material, checking agents end to end.

## Snapshot before anything tears down

1. Save every Lambda's code, each state machine definition, notebook, template, agent code, evaluator and prompt, plus the config values and any result numbers, to a local folder.
2. Do it before the step that can end the account. Sandbox accounts can be torn down within minutes of the timer running out (1 to 6 minutes observed), and console credentials can be revoked the moment a task is marked complete, after which the Lambda list, editor and batch list all fail with an invalid token.
3. Mask account IDs, bucket suffixes, resource IDs, domains and anything named `*SECRET*` in what you save.
4. Record what you could not copy, for example functions whose `lambda:GetFunction` is denied by an SCP.
5. A check that resources exist isn't a check that they work. A setup can look complete with a model its role can't invoke, a generator that returns broken output behind HTTP 200, or a pipeline that rewards toxic text. Test what the task actually asks for.

- Credentials can be revoked the moment a completion check passes. Save web ACL JSON, lifecycle JSON, function code and key IDs before you run one.
- Don't deactivate Amazon Inspector to force a rescan: its findings are gone afterwards.

## Plan the work

- Read all the requirements before you start. A step that looks cosmetic, such as removing an unused async destination, can be one of them.
- Start the slow work early and do console tasks while it runs. Glue jobs, Knowledge Base creation and sync, MSK cluster config (30 minutes or more) and MSK Connect updates take minutes.
- Batch changes to one resource into one update. One gateway edit for client ID, target ARN and new target, and one orchestrator update for client ID, env vars and VPC mode, save several redeploy waits.
- Order work that touches the same table: finish a rollback before another job changes the table's properties, and run schema fix, then partition fix, then re-ingest.
- Use the exact name the spec gives for anything you create. Scripts and checks downstream look resources up by that name, and a name with an added random suffix won't match.
- Follow the spec's dependency order exactly (callee first, then the ARN constant, client, type copies, wiring, then redeploy). Out of order, the errors show up several steps later and point elsewhere.
- Re-run the traffic or the transfer right before you read traces, so you look at a fresh trace ID. To test an alarm, plan two runs: one failing run that drives it to ALARM, then one fixed run that brings it back to OK.
- When an automated assistant drives the account, leave permission removals (detaching an IAM policy) for last. They count as permission changes that need a person to approve.

- Start the slow resources first: a DMS replication instance took 15 to 20 minutes and an MSK cluster or configuration update about 30 (observed in testing).
- Do any step that needs another person's sign-in early, because the account can expire while you wait.
- With console-only access, judge progress by the resource's State, not by an operation's percentage.

- Save as you go, not only at the end: a timed-out session can re-provision the account with new resource names.
- Run slow operations in the background while you do other work. An EKS cluster took about 12 minutes, a DAX cluster about 25 and an RDS modification 5 to 10 (observed in testing).
- Without CloudShell or CloudTrail event history, query the trail's S3 logs with Athena instead.

## Find out what your role can do

- Probe before you plan. One role had `DescribeTable` and `ListRoles` denied while `Scan`, `GetItem`, `PutItem` and the AgentCore control plane worked, so table keys had to come from the spec. Another could manage AgentCore and read Cognito but not write SSM or Cognito.
- Expect CloudShell to be disabled, and plan to use the console or a provided browser IDE.
- `iam:PassRole` denied can mean a wrong role name, not a missing permission. A guessed `..._exec_role_...` was really `..._execution_role_...`; copy role names from IAM.
- Some verify calls are denied even when create works (`logs:DescribeMetricFilters`), so check the result another way.
- When the CLI can do it, use the CLI for runtimes: one `create-agent-runtime` call sets the artifact, authorizer (clients, scopes, custom claims), env vars and the header allowlist, and the console can't set the allowlist. A script can create four runtimes and wait for READY in a few minutes.
- Many `update-*` calls replace the whole config. Build them from the matching `get-*` output. `get-agent-runtime` can return `protocolConfiguration: null`; set `{"serverProtocol": "HTTP"}` explicitly or the CLI rejects the update.
- In a Session Manager terminal, `sudo su - ec2-user` first, and chain slow creates with a wait loop that also stops on failure:

```bash
for i in $(seq 120); do   # 10 minutes at most
  s=$(aws bedrock-agentcore-control get-gateway --gateway-identifier "$GW" --query status --output text)
  case "$s" in READY) break ;; *FAIL*|*UNSUCCESSFUL*) echo "gateway $s"; break ;; esac
  sleep 5
done
```

- Restricted roles often lack read calls such as `lambda:GetFunction`, `es:DescribeDomain` or `elasticloadbalancing:RegisterTargets`, and CloudShell. Check in the first minute and plan console steps for the rest.

## Console editors and forms

- Read each setting back after saving. A save from a background tab did nothing, and iframes and editors drop typed text.
- Check the defaults: the default VPC, the wrong subnet, an SSH rule, private subnets and the default security group in ECS. The VPC endpoint wizard quietly fell back to the default security group when a click missed; check the endpoint's Security groups tab.
- In an IAM role picker, choose the role ARN entry. "Use: typed text" stores a bare name, which fails ARN validation.
- Ace editors (IAM JSON, SNS filter policy, Glue schema, MSK config): set the value through the editor object, then type a space and Backspace so the form state picks it up. Without the keystroke, Save can submit the old value.

```js
const ed = document.querySelector('.ace_editor').env.editor;
ed.setValue(JSON.stringify(policy, null, 2), 1);   // then click in, type " " and Backspace
```

- In the IAM JSON editor, change only the target `Sid` and leave the other statements alone. "Review and save" loads lazily: wait for the permissions summary before clicking, then check that Policy versions went up by one.
- The Lambda code editor is a cross-origin iframe, so scripts can't reach it. Use the keyboard: Ctrl+G goes to a line, Ctrl+H and Ctrl+Alt+Enter replace all, Ctrl+/ toggles a comment, Ctrl+Shift+U deploys. Find and replace is safer than typing, which auto-indents and auto-closes brackets. A deploy can hang in full-screen mode.
- In the Lambda test-event editor, Ctrl+A, Delete, then type one-line JSON. Test runs the modified event without saving it, and the page text can still show the old event. In the env var and JSON editors, Shift+Alt+F formats the JSON and doubles as a syntax check.
- To replace a plaintext secret in env vars, rename the key (`DB_PASSWORD` to `DB_PASSWORD_SECRET_ARN`) and paste the secret's ARN as the value.
- Modal dialogs (guardrail PII and regex) often need a second Confirm click, because the first only blurs the field. Escape can clear an S3 URI field. Number and ARN inputs can append to the placeholder, so select all before typing. The Lambda ARN autocomplete on gateway targets can concatenate values. Lake Formation forms re-render while you type. Re-check each value before saving.
- Glue Studio: Save before Run, and reopen the job before reading another job's script, because the editor can keep showing the previous one. Athena: switch to the workgroup that holds the result location first, and run one statement per execution.
- RDS Query Editor: connect with the admin secret's ARN. Statements separated by `;` run together, but run `$$`-quoted function bodies on their own.
- CloudWatch runs in an iframe that scripts and find can't see; drive it with screenshots. The alarm wizard's statistic defaults to Average, so type `Sum` and pick it.
- Collapsed sections hide inputs with a zero-size box. Expand the section, scroll the input into view, then click.
- The Cognito machine-to-machine wizard quietly creates a `default-m2m-resource-server-*` and gives the client its scope. Edit the client afterwards to keep only the intended scope.
- A policy create can fail after the console reports success. Read the status column after every create; one Cedar policy went to Create failed with "Policy references an action that does not exist on the target gateway" even though the preview validated it.
- Script clicks on radio buttons (`input[type=radio][value=ACTIVE]`) and reading `.checked` back worked better than coordinate clicks after scrolling. Form element references taken right after page load can go stale, so find the inputs again if typed values don't appear.
- Deep links to a batch evaluation's detail page failed with "Unable to load content". Open it from the list.
- A pop-up's beforeunload dialog can block the other tabs. Dismiss it before you continue.
- A sign-in bounce can re-provision a sandbox account with a new bucket suffix, reset env vars and a missing trigger. Check them again after any sign-in. Short-lived accounts can also reset after a few days, so keep your edited scripts locally to recreate jobs quickly.
- Lex: the slot-type list pages at 10, so use its search. The Plain text view takes one utterance per line. Slot defaults sit under Advanced options; click Update slot before Save intent, and build once after all intents exist.
- Lambda: add triggers from Function overview, because the Add trigger deep link redirects. A new SQS trigger shows Creating for a few minutes. "Download function code .zip" gets every file of a multi-file function.
- Glue Studio defaults to a newer Glue version than an existing job may need, and its script editor isn't Ace (Athena's is), so the Ace trick above doesn't apply. In the Comprehend real-time textarea, Ctrl+A types "a"; use Clear text.
- A browser in HTTPS-First mode blocks http-only test apps. Check the target group's health instead of loading the page.
- Downloads can land renamed (`index (1).html`). Check the file name before you diff or upload it.
- Let the account owner type card numbers and passwords themselves.

## Working through a browser IDE

- code-server needs the password from the stack outputs, and you type it yourself. When a gateway has no inbound auth (check its Inbound Auth type), you can test it with `curl` and skip the IDE.
- Read files without the editor: run `python3 -m http.server 8765 --bind 127.0.0.1` in the app folder and fetch `/proxy/8765/<path>` from the IDE tab. The proxy is authenticated and returns whole files. Stop the server afterwards.
- Three traps with that proxy: `.md` files download unless the server forces `text/plain`; CloudFront caches `/proxy/...` by path and ignores the query string, so give each output file a new name; and page-text extraction collapses whitespace, which loses Python indentation.
- Patch with a script, not by hand. Back up the folder, write one Python patch per area in a quoted heredoc, assert each replacement matches once, then compile:

```bash
set +H   # so "!" is not history-expanded
cp -r src src.bak
python3 - <<'PYEOF'
from pathlib import Path
p = Path("src/app.py"); s = p.read_text()
old, new = "timeout=60", "timeout=10"
assert s.count(old) == 1, s.count(old)
p.write_text(s.replace(old, new))
PYEOF
python3 -m py_compile src/app.py && md5sum src/app.py   # compare with your tested local copy
```

- Click into the terminal before every command when a person shares the IDE. Focus once moved to the Explorer and a whole command went nowhere; check that a command ran before trusting its output file.
- Copy big bundles out through a temporary `<textarea>`, real Ctrl+A and Ctrl+C keystrokes, then `Get-Clipboard -Raw`, and redact secrets before saving.

## Notebooks

- JupyterLab ignores synthetic clicks and key events. Use real key presses such as Shift+Enter.
- Quote version pins in notebook shell lines: `!pip install "sagemaker<3.0"`. Unquoted, the `<` is a shell redirect and nothing is installed. Restart the kernel after installing.
- The contents API is the reliable way to read notebooks and files: `fetch('/api/contents/<path>?content=1', {cache: 'no-store'})`, because the browser caches GETs.
- A conda kernel can be running base Python. Check `sys.executable`. The registered kernel name can differ from the notebook metadata (`conda_pytorch` against `conda_pytorch_p310`); check `jupyter kernelspec list`.
- Run long notebooks headless so a browser hiccup can't stop them, and every cell's output is saved:

```bash
nohup jupyter nbconvert --to notebook --execute --ExecutePreprocessor.kernel_name=conda_pytorch \
  --ExecutePreprocessor.timeout=-1 train.ipynb --output train.executed.ipynb &
```

- Shut down earlier kernels before a GPU notebook, or the 8-bit load and training run out of memory. Check with `nvidia-smi`.
- `aws sagemaker wait endpoint-in-service --endpoint-name NAME` blocks until the endpoint is ready or fails, which beats a sleep loop. The model shows up in `list-models` within seconds, long before the endpoint is InService.
- The browser automation layer blocks results that look like tokens or query strings. Return parsed numbers, not raw text. Keep each automation batch under about a minute of waits.

## Snapshot tricks without the CLI

- CloudFormation, stack, Template tab, Copy template, then `Get-Clipboard -Raw` saves the whole template, and inline Lambdas can be extracted from it.
- Lambda, Download, "Download both" gives the code plus the SAM `template.yaml`.
- S3-hosted Lambda code needs "Download function code", which fails when `lambda:GetFunction` is denied.
- A SHA-256 of the deployed Lambda zip proves which code is running.

## Reading the provided material

- Instructions drift from the deployed code and the console: renamed labels, wrong line numbers, an `eval` call that isn't there, wrong stage order and wrong date formats. Trust what you observe.
- Provided helper code is often buggy: `hits[1]` instead of `hits[0]`, `reward[0]` on sorted labels, and substring job reuse that can pick a FAILED job. Read it before you reuse it.
- Read a provided Lambda before running it. One showed the event format, that evaluators are passed as IDs, and that a judge evaluator is appended automatically, which turned trial and error into one run.
- A spec that says "sub=username" can be wrong for the IdP. The Keycloak `sub` was a UUID, and the downstream check matched `preferred_username`.
- Take setup notes literally: "editing the file changes nothing until you re-run the seed" and "a fix you haven't published has no effect" mean exactly that.

## Checking agents end to end

- Test through the real UI: one tool question, one Knowledge Base question and one stated preference. Then open a new session and ask what it remembers.
- A helper test can fail on an MCP protocol-version mismatch even when auth worked. If `initialize` returns HTTP 200, the authorizer is fine.
- Turning on policy enforcement blocked the read-only tool at once, because enforcement is default deny. Write the permits for safe tools before switching the gateway to enforce.
- Gateway protocol errors come back as HTTP 400 with a JSON-RPC body. Parse the body instead of raising on the status.
