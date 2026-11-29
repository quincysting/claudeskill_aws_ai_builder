# Containers and compute: EKS, ECS and Batch

Contents: pick the compute, EKS clusters with eksctl, the AWS Load Balancer Controller, Ingress to an ALB with path routing, one ALB for several services, workload manifests, ECS task definitions and revisions, run-task networking, DAX in front of DynamoDB, balance updates that lose money, Step Functions to AWS Batch, sizing a fan-out, Batch jobs stuck in RUNNABLE, job code and images, scripts, doc sources. ECS services behind an ALB (health checks, endpoints for Fargate in private subnets, HTTPS) are in `serverless-apps.md` under "Containers behind an ALB"; VPC endpoints and endpoint policies are in `network-and-iam.md`; `asl_lint.py` and Step Functions for ML are in `training-and-pipelines.md`. Rules marked "observed in testing" were seen in practice but aren't stated in the AWS docs.

## Pick the compute

| Workload | Service |
|---|---|
| Long-running HTTP services, when the team already runs Kubernetes | EKS with the AWS Load Balancer Controller |
| Long-running HTTP services without Kubernetes | ECS on Fargate behind an ALB |
| Many independent jobs of minutes to hours (a pricing grid, a risk run) | AWS Batch, fanned out by a Step Functions Map or an array job |
| Short event handlers | Lambda (see `serverless-apps.md`) |

## EKS clusters with eksctl

- In an eksctl config, `managedNodeGroups` creates EKS managed node groups and `nodeGroups` creates self-managed ones. A file that says `nodeGroups:` gives you nodes you patch and replace yourself, whatever its comments say.
- `iam.withOIDC: true` creates the cluster's IAM OIDC provider, which IAM roles for service accounts (IRSA) need. Without it, add the provider later with `eksctl utils associate-iam-oidc-provider`.
- Set `privateNetworking: true` to keep nodes in private subnets; otherwise nodes in public subnets get public IPs.
- Creating a cluster took about 12 minutes in testing. Start it first and build and push the images while it runs.
- Give each service its own IAM role. AWS recommends EKS Pod Identity unless you have a specific need for IRSA. Pods without a service account role fall back to the node role, so every pod on the node can do whatever that role allows.
- Pods that don't need the instance metadata service shouldn't reach it. Require IMDSv2 on the nodes with a hop limit of 1, so the node role's credentials stay on the node; pods without a role of their own then get no AWS credentials at all. An app that does need instance metadata needs a hop limit of 2.

```yaml
apiVersion: eksctl.io/v1alpha5
kind: ClusterConfig
metadata: {name: example-cluster, region: us-east-1}
iam: {withOIDC: true}
managedNodeGroups:
  - name: ng-default
    instanceType: t3.medium
    minSize: 2
    desiredCapacity: 2
    maxSize: 4
    privateNetworking: true
addons:
  - {name: vpc-cni}
  - {name: coredns}
  - {name: kube-proxy}
  - {name: eks-pod-identity-agent}
```

## The AWS Load Balancer Controller

- Install it with Helm and an IAM role made for its service account beforehand, and tell the chart not to create the service account (`serviceAccount.create=false`, `serviceAccount.name=aws-load-balancer-controller`). AWS recommends Helm unless you have an advanced setup such as restricted network access; the manifest install also needs cert-manager. Editing the controller's release manifest by deleting its ServiceAccount block by line number with `sed` deletes the wrong lines as soon as the upstream file changes.
- The controller runs an admission webhook. Wait for its deployment before you apply Services and Ingresses; otherwise `kubectl apply` fails with `failed calling webhook` (observed in testing).
- Use a controller release that supports your cluster's Kubernetes version; old pinned releases in install scripts go stale.

```bash
eksctl create iamserviceaccount --cluster "$CLUSTER" -n kube-system --name aws-load-balancer-controller \
  --role-name AmazonEKSLoadBalancerControllerRole \
  --attach-policy-arn "arn:aws:iam::111122223333:policy/AWSLoadBalancerControllerIAMPolicy" --approve
helm repo add eks https://aws.github.io/eks-charts && helm repo update eks
helm install aws-load-balancer-controller eks/aws-load-balancer-controller -n kube-system \
  --set clusterName="$CLUSTER" --set serviceAccount.create=false \
  --set serviceAccount.name=aws-load-balancer-controller
kubectl -n kube-system rollout status deploy/aws-load-balancer-controller --timeout=180s
```

## Ingress to an ALB with path routing

- With `alb.ingress.kubernetes.io/target-type: ip`, the ALB registers pod IPs directly and the Service can stay `ClusterIP`. `instance` registers the nodes and needs a `NodePort` or `LoadBalancer` Service. A `NodePort` Service next to `target-type: ip` is a leftover from instance mode.
- `pathType: Prefix` on `/orders` became a listener rule matching `/orders` or `/orders/*`, and requests for any other path got the default fixed 404 (observed in testing).
- The ALB passed the path through unchanged, so each app had to serve its routes under its own prefix (`/orders/view`, not `/view`) (observed in testing).
- Put `alb.ingress.kubernetes.io/healthcheck-path` on each Service when the services answer health checks on different paths; one path on a shared Ingress fits only one of them.
- An internet-facing Ingress needs HTTPS: an ACM certificate, both listen ports and a redirect. A WAF web ACL and Cognito or OIDC authentication also go on as annotations.
- The first 200 came about 3 minutes after the Ingress was applied. Until the ALB is active, its DNS name resolves and the targets pass health checks, probes get DNS or connection errors, not 503s (observed in testing).
- Chrome upgrades `http://` to HTTPS, which fails on an HTTP-only ALB; test with `curl` first (see `serverless-apps.md`).

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: orders
  namespace: shop
  annotations:
    alb.ingress.kubernetes.io/group.name: shop           # several Ingresses, one ALB
    alb.ingress.kubernetes.io/group.order: "20"
    alb.ingress.kubernetes.io/scheme: internet-facing
    alb.ingress.kubernetes.io/target-type: ip
    alb.ingress.kubernetes.io/listen-ports: '[{"HTTP": 80}, {"HTTPS": 443}]'
    alb.ingress.kubernetes.io/ssl-redirect: "443"
    alb.ingress.kubernetes.io/certificate-arn: arn:aws:acm:us-east-1:111122223333:certificate/example
spec:
  ingressClassName: alb
  rules:
  - http:
      paths:
      - {path: /orders, pathType: Prefix, backend: {service: {name: orders, port: {number: 80}}}}
```

## One ALB for several services

- When two teams' files define the same Ingress object (same namespace and name), the second `kubectl apply` replaces the first one's rules. It keeps working only while the second file repeats the first service's paths; drop one and that service silently leaves the ALB.
- Give each service its own Ingress with the same `alb.ingress.kubernetes.io/group.name`. The controller merges the group into one ALB, each team owns only its own rules, and `group.order` (1 to 1000, lowest first; Ingresses without it count as 0) sets the order between them.
- `k8s_manifest_lint.py lint` reports the shared-object case: an error when the last file drops paths, a warning when every file repeats every path.

## Workload manifests

- Deploy by digest (`repo@sha256:...`). With `:latest`, a re-push changes what the next pod restart runs, and a rollback means nothing.
- Set resource requests and a readiness probe on every serving container, run at least 2 replicas spread across AZs, and add a PodDisruptionBudget. With 1 replica, every node drain or rollout is an outage; with no probe, traffic reaches pods before the app is up; with limits only, requests default to the limits.
- Don't ship a development server: no debug mode, no root user, and a Dockerfile `EXPOSE` that matches the port the app listens on.
- Update pinned dependencies and turn on ECR image scanning; old pins carry published CVEs.
- A role without `ecr:DescribeRepositories` can still deploy: the image URI follows from the account, Region and repository name, and `docker push` prints the digest.
- Run the linter on the whole file set before `kubectl apply`. It catches placeholders left in (`[Enter ...]`, which YAML parses as a list) and the shared-Ingress overwrite before they reach the cluster.

```bash
python scripts/k8s_manifest_lint.py lint k8s/*.yaml          # 0 clean or warnings, 1 errors, 2 bad input
python scripts/k8s_manifest_lint.py probe "$ALB_DNS" --paths /orders /payments   # 0 only if all are 200
```

## ECS task definitions and revisions

- ECS behind an ALB (health checks, endpoints, HTTPS, the console's preselected subnets) is in `serverless-apps.md`.
- To change one environment variable, register a new revision of the same family: describe the current revision, drop the fields only describe returns (`taskDefinitionArn`, `revision`, `status`, `requiresAttributes`, `compatibilities`, `registeredAt`, `registeredBy`; the docs don't list them, but registering with them failed in testing), change the value and register it. `ecs_taskdef.py revise` does this offline, keeps the tags and lints the result.
- The first revision in a family is 1 and every registration after it gets the next number, so numbers keep counting after earlier revisions are deregistered or deleted. Refer to the family name (the latest ACTIVE revision) or read the number back; don't assume it.
- Use separate task and execution roles. The task role is what the app's code uses; the execution role is what the ECS agent uses to pull the image, fetch secrets and write logs. One role for both gives the app the agent's rights and the agent the app's.
- Pass secrets with `secrets` and `valueFrom` (Secrets Manager or SSM Parameter Store), not as plain `environment` values.
- An app that builds its database client at import time from an environment variable stops at start-up on a bad value, before it serves a request. Check the stopped task's reason and its logs first.
- Don't print items or connection settings; they end up in CloudWatch Logs with the account data in them.

## Run-task networking

- With every subnet of the VPC selected and a public IP, ECS can place the task in a private subnet. The task gets a public IP, but its route table has no internet gateway route, so the IP doesn't answer. Choose only public subnets for a task that needs a public IP, or put it behind an ALB.
- In the console's run-task form, changing the VPC reset the subnets to all of them and the security group to `default` (observed in testing). Pick both again after any VPC change.
- `ecs_taskdef.py network` reads `describe-subnets` and `describe-route-tables` output and fails when a public IP meets a private subnet.

## DAX in front of DynamoDB

- DAX has an item cache for GetItem and BatchGetItem and a query cache for Query and Scan. They are separate, and each has a TTL of 5 minutes by default; a custom parameter group changes it.
- A write through DAX updates the item cache, but updates to the item cache or to the table don't invalidate or change cached Query and Scan results. An app that reads balances with `Query` can show the old balance until the TTL ends.
- Writes that go straight to DynamoDB bypass DAX, so DAX and DynamoDB disagree for that key until the cached item's TTL runs out.
- A strongly consistent read (`ConsistentRead=True`) through DAX goes to DynamoDB and isn't cached. Read balances that way, or straight from DynamoDB, and cache only read-mostly data.
- A cluster with encryption in transit takes `daxs://` on port 9111; `dax://` on 8111 works only for an unencrypted cluster. The security group on the DAX nodes must allow that port from the app's security group.
- Run at least three nodes across AZs. More nodes (up to 10) add read throughput and availability, not cache size, because every node holds the whole cache. A bigger cache needs a bigger node type, and you can't change the node type of a running cluster.
- DAX bills per node-hour from creation. Creating a 3-node cluster took about 25 minutes in testing, and adding 2 nodes about 6.

```python
from amazondax import AmazonDaxClient
import boto3

dax = AmazonDaxClient.resource(endpoint_url="daxs://app-cache.abc123.dax-clusters.us-east-1.amazonaws.com")
dax.Table("accounts").get_item(Key={"acc_id": 1001})                                   # cached
boto3.resource("dynamodb").Table("accounts").get_item(Key={"acc_id": 1001}, ConsistentRead=True)  # balances
```

## Balance updates that lose money

Read, compute, then write loses updates as soon as two requests touch the same account.

- Change a balance in one conditional update: `SET balance = balance - :a` with `ConditionExpression balance >= :a`, and reject amounts of 0 or less before the call. Without that check, a negative withdrawal raises the balance and a negative deposit lowers it.
- Move money between accounts, and write the ledger row, in one `TransactWriteItems` with a `ClientRequestToken`, so a retry within 10 minutes of the first request finishing doesn't apply it twice. A transaction that writes absolute balances computed in the app is atomic but still loses concurrent updates.
- Transaction IDs from `randint(0, 10000)` collide within an account at about 120 transactions, and `put_item` overwrites the old row. Use a time-sortable ID and `attribute_not_exists` on the put.
- "Last N transactions" with `Limit=N` and `ScanIndexForward=True` on a random sort key returns the N lowest IDs. Use a time-sortable sort key and `ScanIndexForward=False`.
- Check that the account belongs to the caller on every request; a route that checks only "is a customer" lets any customer act on any account number.
- Don't keep request data in module-level globals: one request can then act on accounts left from another user's request.

```python
dynamodb.transact_write_items(ClientRequestToken=request_id, TransactItems=[
    {"Update": {"TableName": "accounts", "Key": {"acc_id": {"N": src}},
                "UpdateExpression": "SET balance = balance - :a", "ConditionExpression": "balance >= :a",
                "ExpressionAttributeValues": {":a": {"N": amount}}}},
    {"Update": {"TableName": "accounts", "Key": {"acc_id": {"N": dst}},
                "UpdateExpression": "SET balance = balance + :a", "ExpressionAttributeValues": {":a": {"N": amount}}}},
    {"Put": {"TableName": "transactions", "Item": ledger_row, "ConditionExpression": "attribute_not_exists(trans_id)"}},
])
```

## Step Functions to AWS Batch

- Inside a Map iteration, `$` is only what ItemSelector (or the deprecated Parameters) builds. If the Map passes only the item, a job state that reads `$.bucket_name` fails at run time until the Map passes that field in.
- A key needs the `.$` suffix for its value to be read as a path. Without it, the job gets the literal string `"$.x"`.
- `Ref::Name` in a job definition's command is filled from SubmitJob `Parameters`, which override the job definition's default `parameters`. Each placeholder must be a command element of its own. A placeholder that neither sets reached the container unreplaced (observed in testing).
- Replace every `<JOB_QUEUE_ARN>`-style placeholder before you create the state machine. `sfn_batch_fanout_check.py` reports placeholders, missing Map context and unbound `Ref::` names as HIGH.
- `batch:submitJob.sync` makes the iteration wait for the job. Add a Retry (it reruns the whole job, so jobs must be idempotent), and `ToleratedFailurePercentage` or a Catch on the Map; in inline mode, one failed iteration fails the whole Map.

```json
"Fan out jobs": {
  "Type": "Map", "ItemsPath": "$.chunks", "MaxConcurrency": 10,
  "ItemSelector": {"ChunkKey.$": "$$.Map.Item.Value", "bucket_name.$": "$.bucket_name",
                   "output_folder.$": "$.output_folder"},
  "ToleratedFailurePercentage": 5,
  "ItemProcessor": {"StartAt": "Submit job", "States": {"Submit job": {
    "Type": "Task", "Resource": "arn:aws:states:::batch:submitJob.sync",
    "Parameters": {"JobName": "grid-chunk", "JobQueue": "arn:aws:batch:us-east-1:111122223333:job-queue/grid",
                   "JobDefinition": "arn:aws:batch:us-east-1:111122223333:job-definition/grid-pricing:1",
                   "Parameters": {"InputFile.$": "$.ChunkKey", "BucketName.$": "$.bucket_name",
                                  "OutputFolder.$": "$.output_folder"}},
    "Retry": [{"ErrorEquals": ["States.TaskFailed"], "IntervalSeconds": 30, "MaxAttempts": 2, "BackoffRate": 2}],
    "End": true}}},
  "End": true}
```

## Sizing a fan-out

- The Map is the throttle, not Batch. With a compute environment of 512 vCPUs and 1-vCPU jobs, `MaxConcurrency: 3` still runs 3 jobs at a time: 101 jobs of about 2 minutes make 34 waves, about 68 minutes, past a 60-minute `TimeoutSeconds`. At 10 at a time, they make 11 waves, about 22 minutes.
- `MaxConcurrency` is an upper bound, and its default of 0 means no limit of its own. An inline Map runs up to 40 iterations at once whatever it says; for more, use Distributed mode, which defaults to 10,000 parallel child executions.
- The item list travels in the state payload, which is capped at 256 KiB. For thousands of items, use a Distributed Map that reads them from S3.
- An array job (`arrayProperties.size`, 2 to 10,000) is one SubmitJob for many children, each reading `AWS_BATCH_JOB_ARRAY_INDEX` (from 0). It has no Map concurrency limit, but the workflow can't route single items.
- A compute environment with minimum 0 vCPUs scales from nothing on each run; the first jobs sat in RUNNABLE for about 3 minutes while instances started (observed in testing).
- `sfn_batch_fanout_check.py --items N --chunk-size K --job-minutes M --max-vcpus V` does the wave arithmetic and flags the timeout and payload limits.

## Batch jobs stuck in RUNNABLE

- Read the compute environment's status and status reason first. A service control policy that denies the Batch service role `autoscaling:UpdateAutoScalingGroup` leaves the environment `INVALID`: desired vCPUs rise, the Auto Scaling group stays at 0, and no instance launches.
- Other causes: not enough instance capacity for the allowed types (`INSUFFICIENT_INSTANCE_CAPACITY`), `maxvCpus` too small for the job, the job asks for more vCPUs or memory than any allowed instance type has, the account's EC2 vCPU quota is used up, the instance role or profile is missing, or the subnets have no route to ECS, ECR and S3 (a NAT gateway or VPC endpoints, see `network-and-iam.md`).
- Set `jobStateTimeLimitActions` on the job queue (state `RUNNABLE`, action `CANCEL`, `maxTimeSeconds`), so jobs that can never be placed are cancelled with a reason instead of waiting forever.

## Job code and images

- Fetch-and-run images download a zip from S3 at start and run it. You can change code without rebuilding, but anyone who can write that prefix runs code in every job. Bake the code into a versioned image, or lock the prefix down to CI.
- Pin the base image and packages: `FROM amazonlinux:latest` with unpinned `pip install` builds something different every time.
- Give jobs their own job role, scoped to the prefixes they read and write, not the Batch service role.
- When every job runs `aws s3 sync . s3://bucket/logs/`, concurrent jobs overwrite the same log key. Write under a per-job prefix such as `logs/$AWS_BATCH_JOB_ID/`, or use CloudWatch Logs only.
- A job queue takes up to 3 compute environments and tries them in order; a later one scales up only when the earlier ones reach `maxvCpus` or can't fit the job, so Spot first and On-Demand after works as a fallback. EC2 and Fargate environments can't be mixed in one queue, nor can architectures. Spot suits idempotent pricing jobs.
- Ten records per container is mostly start-up time. Size chunks so each job runs for minutes.

## Scripts

| Script | Use |
|---|---|
| `k8s_manifest_lint.py` | Cross-file manifest checks before `kubectl apply`, and `probe` for the ALB paths |
| `ecs_taskdef.py` | `revise` (new revision payload), `lint` (DAX endpoint, secrets in env, roles, tags, logs), `network` (public IP in a private subnet) |
| `sfn_batch_fanout_check.py` | Map + submitJob lint, `Ref::` cross-check, waves and wall time against `TimeoutSeconds` |

## Doc sources

- EKS: eks/latest/userguide/aws-load-balancer-controller.html, lbc-helm.html, lbc-manifest.html, eksctl/nodegroup-managed.html, alb-ingress.html, pod-identities.html, iam-roles-for-service-accounts.html, enable-iam-roles-for-service-accounts.html, managed-node-groups.html; eks/latest/best-practices/identity-and-access-management.html
- Elastic Load Balancing: elasticloadbalancing/latest/application/listener-update-rules.html, target-group-health-checks.html
- ECS: AmazonECS/latest/developerguide/task_definition_parameters.html, task-definition-state.html, task-iam-roles.html, task_execution_IAM_role.html, specifying-sensitive-data-secrets.html, fargate-task-networking.html; AmazonECS/latest/APIReference/API_RegisterTaskDefinition.html
- DAX: amazondynamodb/latest/developerguide/DAX.concepts.html, DAX.consistency.html, DAX.cluster-management.html, DAXEncryptionInTransit.html, bp-understanding-billing.html; amazondynamodb/latest/APIReference/API_dax_Endpoint.html
- DynamoDB: amazondynamodb/latest/APIReference/API_TransactWriteItems.html, amazondynamodb/latest/developerguide/transaction-apis.html
- Step Functions: step-functions/latest/dg/state-map-inline.html, state-map-distributed.html, input-output-itemselector.html, connect-batch.html, service-quotas.html, welcome.html
- AWS Batch: batch/latest/userguide/job_definition_parameters.html, example-use-parameters.html, array_jobs.html, job_queue_parameters.html, job_stuck_in_runnable.html; batch/latest/APIReference/API_SubmitJob.html, API_CreateJobQueue.html
