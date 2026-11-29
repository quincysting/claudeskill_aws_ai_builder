# Private networking and IAM

Contents: reaching Bedrock from a private subnet, gateway and interface endpoints, SageMaker in a private VPC, what decides every call and which denial is which, restricting a resource to an endpoint, least privilege examples, Service Catalog for self-service resources, Transit Gateway hub and spoke, load balancer chains across VPCs, VPC Lattice, security groups with managed prefix lists, ALB access logs and alarms, console steps that trip people, doc sources. API Gateway authorization is in `serverless-apps.md`, WAF and CloudFront-to-ALB protection in `security-and-compliance.md`.

## Reaching Bedrock from a private subnet

- With no route and no endpoint, the call hangs until the function times out, and the error gives no cause.
- For model calls, create the interface endpoint `com.amazonaws.<region>.bedrock-runtime`. The `bedrock` endpoint is the control plane. Agents and KB queries use `bedrock-agent-runtime`.
- The endpoint's security group must allow 443 from the function's security group. Turn on private DNS so the SDK's normal hostname resolves to the endpoint, with no code change.
- Every AWS service the function calls needs its own route: Secrets Manager, STS, CloudWatch Logs and so on.
- Put the endpoint in every AZ the function runs in. Adding a second AZ to the endpoint doesn't make the function or the database multi-AZ.

Bedrock's endpoint suffixes (Bedrock user guide, vpc-interface-endpoints):

| `com.amazonaws.REGION.` | Calls |
|---|---|
| `bedrock-runtime` | InvokeModel, Converse, ConverseStream, ApplyGuardrail |
| `bedrock` | Control plane, such as creating and updating guardrails |
| `bedrock-agent` | Agents and Knowledge Bases build time, such as CreateKnowledgeBase and StartIngestionJob |
| `bedrock-agent-runtime` | Retrieve, RetrieveAndGenerate, InvokeAgent |
| `bedrock-mantle` | Bedrock Mantle API actions |

```python
ec2.create_vpc_endpoint(
    VpcEndpointType="Interface", VpcId=vpc_id,
    ServiceName=f"com.amazonaws.{region}.bedrock-runtime",
    SubnetIds=[subnet_a, subnet_b],                 # one subnet per AZ the callers run in
    SecurityGroupIds=[endpoint_sg],                 # inbound 443 from the callers' security group
    PrivateDnsEnabled=True,                         # off: pass endpoint_url to every client
    PolicyDocument=json.dumps(endpoint_policy),
)
```

The default endpoint policy allows full access. Name the models instead:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": "*",
    "Action": ["bedrock:InvokeModel"],
    "Resource": ["arn:aws:bedrock:REGION::foundation-model/amazon.nova-micro-v1:0",
                 "arn:aws:bedrock:REGION::foundation-model/amazon.nova-pro-v1:0"]
  }]
}
```

- `Principal: "*"` here means anyone in the VPC whose own permissions allow the call. It is a second limit, not an identity control.
- Converse is covered by `bedrock:InvokeModel`. Streaming needs `bedrock:InvokeModelWithResponseStream` as well.
- Observed timings: attaching a function to a VPC took about 3.5 minutes; the first call through a new endpoint took 54.1 s against a 60 s limit and the next 2.6 s; a second AZ was Available in about 36 s, and calls took about 15.7 s instead of 0.34 s for the next couple of minutes.
- Budget every call in the path, not just the model. For example, 8 s for the secret, 20 s for the database and 28 s for the model is 56 s against a 60 s function. `read_timeout` applies per read, and a database connection takes several round trips.
- Short timeouts turn a dead route into a named error instead of a function timeout, but they also remove automatic retries on throttling.

## Gateway and interface endpoints

| | Gateway | Interface |
|---|---|---|
| Services | S3, DynamoDB | Most others |
| Attaches to | Route tables, as prefix-list routes | Subnets, as an ENI |
| Security group | None | Yes, allow 443 |
| DNS | Not needed | Private DNS option |
| Cost | No hourly charge | Hourly, per AZ, plus data |
| Observed readiness | Available at once | Pending, then Available in about 2 minutes |

Pulling an image from ECR in a private subnet needs `ecr.api`, `ecr.dkr` and the S3 gateway endpoint, because image layers come from S3. Fargate with the awslogs driver also needs `logs`. `scripts/secure_sm_catalog.py ecr-gaps --vpc-id ...` lists what's missing, and `check-endpoint` compares an endpoint with the settings you expected.

| Endpoint | Why |
|---|---|
| `com.amazonaws.REGION.ecr.api` (Interface) | ECR API calls such as `GetAuthorizationToken` and `DescribeImages` |
| `com.amazonaws.REGION.ecr.dkr` (Interface, private DNS required) | The Docker registry API that `docker pull` and `push` use |
| `com.amazonaws.REGION.s3` (Gateway) | Image layers |

- `ecr.api` alone isn't enough for a pull, even when a check accepts it.
- `ecr-gaps` checks only that the endpoints exist, are available and (for `ecr.dkr`) have private DNS. Neither command reads security-group rules.
- Private DNS needs the VPC's DNS hostnames and DNS support turned on.
- The service filter lists two `com.amazonaws.REGION.s3` rows, one Gateway and one Interface. Pick by the Type column.
- Interface endpoints don't show up in route tables, so a route-table review alone can't tell whether ECR or Logs endpoints exist.

## SageMaker in a private VPC

| Endpoint | For |
|---|---|
| `com.amazonaws.REGION.sagemaker.api` | The SageMaker API, including `CreatePresignedNotebookInstanceUrl` and `CreatePresignedDomainUrl` |
| `com.amazonaws.REGION.sagemaker.runtime` | `InvokeEndpoint` from functions and apps in the VPC |
| `aws.sagemaker.REGION.notebook` | The notebook instance UI |
| `aws.sagemaker.REGION.studio` | Studio |
| `com.amazonaws.REGION.sts`, `logs` | Role sessions and logs. A lifecycle config can point STS at the regional endpoint |
| `com.amazonaws.REGION.s3` (Gateway) | Training data, model artifacts, image layers |
| `com.amazonaws.REGION.servicecatalog` | SageMaker Projects templates in Studio |

Sources: SageMaker developer guide (interface-vpc-endpoint, notebook-interface-endpoint, studio-interface-endpoint) and re:Post sagemaker-studio-jupyterlab-connect.

- Create the `sagemaker.api` endpoint along with the notebook or Studio endpoint (before it, for notebooks), so the presigned-URL call also goes through the VPC (SageMaker developer guide).
- An endpoint doesn't stop people outside the VPC from opening the notebook. Deny the presigned-URL call unless it comes through your endpoints, for every principal that could make it. List both the API endpoint and the notebook endpoint (SageMaker developer guide):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "NotebookOnlyThroughTheVpc",
    "Effect": "Deny",
    "Action": "sagemaker:CreatePresignedNotebookInstanceUrl",
    "Resource": "*",
    "Condition": {"StringNotEquals": {"aws:SourceVpce": ["vpce-EXAMPLE-api", "vpce-EXAMPLE-notebook"]}}
  }]
}
```

- This also blocks Open JupyterLab in the console, and the URL, once issued, works from anywhere on the internet (SageMaker developer guide).
- Set `DirectInternetAccess=Disabled`, and `RootAccess=Disabled` unless users need it. Templates often default root access to Enabled.
- Run training jobs in the VPC with `VpcConfig` (private subnets and security groups) and an S3 gateway endpoint for data and artifacts. Subnets in several AZs give SageMaker a larger capacity pool (SageMaker developer guide, train-vpc and train-get-capacity).
- `EnableNetworkIsolation` blocks the container's outbound calls, while input channels and logs still work. With isolation on, the container gets no AWS credentials, with or without `VpcConfig` (re:Post sagemaker-access-network-isolation).
- A function in a private subnet that calls an endpoint needs the `sagemaker.runtime` endpoint, and fails the same way as a Bedrock call without one (SageMaker developer guide).

## What decides every call, and which denial is which

1. The network path (a route or an endpoint, and security groups). A failure here gives no denial, only a timeout.
2. The endpoint policy.
3. The role's identity policy, plus any resource policy, permission boundary, SCP or RCP.

A policy denial names the policy type, for example "with an explicit deny in a VPC endpoint policy". The IAM policy simulator doesn't reliably model endpoint policies, so confirm with a real call from inside the VPC.

| Cause | What you see |
|---|---|
| No route and no endpoint | A hang until the function timeout. With short timeouts, `ConnectTimeoutError` or `EndpointConnectionError` |
| Database with no route | `OperationalError 2003` after about 10 s |
| Endpoint policy | AccessDenied "... because no VPC endpoint policy allows the bedrock:InvokeModel action" |
| Role policy | AccessDenied "... because no identity-based policy allows the bedrock:InvokeModel action" |
| Policy change still applying | The old denial for about a minute after the save, while the policy reads back correctly |

Name the layer in the logs:

```python
def diagnose(err) -> str:
    if "secretsmanager:" in str(err) or "//secretsmanager." in str(err):
        return "secrets"
    if type(err).__name__ in {"ConnectTimeoutError", "EndpointConnectionError"}:
        return "no_route"
    message = getattr(err, "response", {}).get("Error", {}).get("Message", "")
    if "VPC endpoint policy" in message:
        return "endpoint_policy"
    if "identity-based policy" in message:
        return "role_policy"
    return "unknown"
```

- Change one layer at a time when testing. Switching the model before widening the endpoint policy shows the endpoint denial first and the role denial after it.
- Check the role with the simulator, and the endpoint separately. With one role per agent, each role should return `allowed` for its own store and `implicitDeny` for every other store:

```bash
aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/APP_ROLE \
  --action-names bedrock:InvokeModel --resource-arns arn:aws:bedrock:REGION::foundation-model/MODEL_ID \
  --query 'EvaluationResults[0].EvalDecision' --output text     # allowed, implicitDeny or explicitDeny
```

- Read every inline policy's JSON. An inline policy with a harmless name can give one agent's role access to another agent's memory table.

Converse needs `bedrock:InvokeModel` and ConverseStream needs `bedrock:InvokeModelWithResponseStream`. Scope both to the model ARNs you use. With a cross-Region inference profile, grant the profile ARN plus the foundation model ARN in every Region it can route to. An SCP that denies other Regions breaks those calls.

## Restricting a resource to an endpoint

A condition on an Allow narrows only that statement, and any other Allow still grants access. To keep a bucket private to an endpoint, deny everything else, and exempt an admin role so you can't lock yourself out:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "OnlyThroughTheEndpoint",
    "Effect": "Deny",
    "Principal": "*",
    "Action": "s3:*",
    "Resource": ["arn:aws:s3:::BUCKET", "arn:aws:s3:::BUCKET/*"],
    "Condition": {
      "StringNotEquals": {"aws:SourceVpce": "vpce-0123456789abcdef0"},
      "ArnNotLike": {"aws:PrincipalArn": "arn:aws:iam::111122223333:role/StorageAdmin"}
    }
  }]
}
```

Conditions under different operators must all match, so the Deny applies only to requests that come from outside the endpoint and from someone other than the admin role. Console requests don't come through your VPC endpoint, so this also blocks console browsing for everyone except the admin role.

`scripts/secure_sm_catalog.py policy s3 --bucket B --vpce-id V --exempt-principal-arn A` writes this policy. `audit-policy file.json --vpc-id ...` warns about an Allow that restricts nothing, a Deny that never fires, a placeholder ID, or an endpoint that isn't in the VPC.

A request that doesn't come through any endpoint has no `aws:SourceVpce` key at all. How each operator treats the missing key decides whether a statement fires (IAM condition operator docs):

| Operator | Missing key evaluates to |
|---|---|
| `StringEquals`, `StringLike` | false |
| `StringNotEquals`, `StringNotLike`, `ArnNotLike` | true |
| Any `...IfExists` | true |
| `ForAllValues:` | true |
| `ForAnyValue:` | false, even when negated |

- So Deny with `StringNotEquals` catches outside requests, and Deny with `ForAnyValue:StringNotEquals` never fires. Allow with `StringEqualsIfExists` or `ForAllValues:StringEquals` lets everyone in. `aws:SourceVpce` is single-valued, so leave the set operators off it.
- Condition key names are case-insensitive (`aws:sourceVpce` is `aws:SourceVpce`), but the values in `StringEquals` aren't.
- An ECR repository policy has the same shape with the pull actions (or `ecr:*`) and no `Resource` element. Pulls come through `ecr.dkr` and API calls through `ecr.api`, so list both endpoint IDs if both must work.
- `aws:SourceVpc` (the VPC ID) is looser: it matches any endpoint in that VPC.
- An endpoint ID that doesn't exist turns a Deny into "deny everyone", including an ID copied from another account.
- If you lock yourself out, fix the policy from inside the VPC. For S3, the account root user can also delete the bucket policy.

## Least privilege examples

- Generated SQL runs as a role that can only read.
- The function role lists exact model ARNs. A role that allows nova-lite and nova-micro but not the Nova Pro the code calls fails at runtime, and a configuration-only check won't notice.
- Object actions need the object ARN: `s3:PutObject` on `arn:aws:s3:::BUCKET` grants nothing, and `arn:aws:s3:::BUCKET-dr/*` is another bucket. Grant it on `arn:aws:s3:::BUCKET/*` (or the prefix you write to).
- No `ec2:*VpcEndpoint*` on `*` for a function, and no PutItem on every table.
- OpenSearch domain policies must not allow `Principal "*"` with `es:*`. Never put a service's master-user credentials in notebook output or in browser JavaScript, and don't pass them as job arguments (`--es_pass`): anyone with `glue:GetJob` reads Glue job arguments. Read them from Secrets Manager at run time, or sign requests with SigV4 and a role.
- Give each agent its own role, scoped to its own store.
- A "read-only" session mode can still run procedures. The real boundary is a read-only database identity: Neo4j without `EXECUTE PROCEDURE`, or Neptune with only `neptune-db:ReadDataViaQuery`.
- Run governed queries from an allow-list of parameterized SQL in a `READ ONLY` transaction, and raise on an unknown name.
- Give a notebook's execution role only the use actions on its KMS key (`Encrypt`, `Decrypt`, `GenerateDataKey*`, `DescribeKey`, `CreateGrant`), never `PutKeyPolicy` or `ScheduleKeyDeletion`.
- Check the resource type in each statement. A statement that scopes `CreateTrainingJob`, `CreateEndpoint` and `DescribeTrainingJob` to a lifecycle-config ARN grants nothing.
- Scope `iam:PassRole` to the role ARNs a service needs. PassRole on `*` with SageMaker, Lambda or CloudFormation create calls lets the caller pass any role, including an admin one (aws-core:aws-iam).
- When a role is missing a permission and a customer managed policy already exists for it, attach that policy rather than writing a new inline one.
- Scope `execute-api:Invoke` to `API_ID/STAGE/VERB/path`; see `serverless-apps.md`.
- Scope a Lex fulfilment Lambda's resource policy (principal `lexv2.amazonaws.com`) with `SourceArn` set to the bot alias ARN (`arn:aws:lex:REGION:111122223333:bot-alias/BOT_ID/ALIAS_ID`), so other bots and aliases can't invoke it. A bot alias takes one Lambda function.
- Don't let guest (unauthenticated) Cognito identities call production bots: keep `lex:RecognizeText` and similar actions off the identity pool's unauthenticated role.

## Service Catalog for self-service resources

- A launch constraint gives provisioning to a launch role, so end users only need Service Catalog actions.
- A launch constraint is set per product in each portfolio, not for the portfolio as a whole. A changed constraint was seen to apply to new launches. The docs also use the launch role when a user updates or terminates a provisioned product, so test what a change does to products already launched before you rely on either.
- A template parameter with one allowed value forces a setting such as `DirectInternetAccess=Disabled` or `RootAccess=Disabled`.
- Read templates before you publish them: a template that lets the role delete its own KMS key and defaults root access to on ships both to every user.

Publishing is five calls (`publish_product` in `scripts/secure_sm_catalog.py`):

```python
port = sc.create_portfolio(DisplayName="ML portfolio", ProviderName="Platform")["PortfolioDetail"]["Id"]
prod = sc.create_product(Name="Private notebook", Owner="Platform", ProductType="CLOUD_FORMATION_TEMPLATE",
    ProvisioningArtifactParameters={"Name": "1", "Type": "CLOUD_FORMATION_TEMPLATE",
                                    "Info": {"LoadTemplateFromURL": template_url}})
pid = prod["ProductViewDetail"]["ProductViewSummary"]["ProductId"]
sc.associate_product_with_portfolio(ProductId=pid, PortfolioId=port)
sc.create_constraint(PortfolioId=port, ProductId=pid, Type="LAUNCH",
                     Parameters=json.dumps({"RoleArn": "arn:aws:iam::111122223333:role/LaunchRole"}))
sc.associate_principal_with_portfolio(PortfolioId=port, PrincipalType="IAM",
                                      PrincipalARN="arn:aws:iam::111122223333:role/EndUserRole")
```

- The launch role needs rights on everything the template creates (CloudFormation, SageMaker, IAM, KMS and S3 for a notebook product).
- As the end user, Service Catalog shows only Products and Provisioned products, and SageMaker lists the new notebook but refuses `DescribeNotebookInstance`.
- A launch whose custom resource polls every 200 s takes about 8 minutes.
- A custom resource must PUT exactly one result to `ResponseURL`, or the stack waits until it times out. Using the Lambda ARN as `PhysicalResourceId` for every resource, or sending FAILED and then SUCCESS on Delete, breaks updates and deletes.
- The native resource does the same job with no Lambda (a sketch):

```yaml
Notebook:
  Type: AWS::SageMaker::NotebookInstance
  Properties:
    InstanceType: ml.t3.medium
    RoleArn: !GetAtt ExecutionRole.Arn
    SubnetId: !Ref SubnetId                 # pass IDs, not Name tags
    SecurityGroupIds: [!Ref SecurityGroupId]
    DirectInternetAccess: Disabled
    RootAccess: Disabled
    KmsKeyId: !Ref NotebookKey
```

- `Ref` on an IAM role returns its name, not its ARN, so an output named `ExecutionRoleArn` built with `Ref` holds a name.

## Transit Gateway hub and spoke

A workload VPC with no internet gateway or NAT, reached only from an edge VPC through a transit gateway, keeps a compromised container from calling out. Its subnet route tables hold `local`, the S3 and DynamoDB gateway endpoints (prefix-list routes) and one route to the edge VPC through the TGW; there is no `0.0.0.0/0`.

- It takes two layers of routing. The TGW route table learns both VPC CIDRs through the default association and propagation. Each subnet route table still needs a route to the other VPC's CIDR with the TGW as target. Missing either side breaks the path.
- Read every route as "this table to the other VPC". A route in the apps VPC to its own CIDR, where the edge VPC's CIDR was meant, leaves return traffic from that AZ with no path.
- CIDRs must not overlap across attached VPCs. A VPC whose CIDR overlaps one already attached still gets its attachment, but its routes aren't propagated to the TGW route table, so nothing reaches it.
- Attach first, then route: the TGW needs a VPC attachment before a route table can target it, and a VPC reaches the TGW only through its own attachment. Pick exactly one subnet per AZ; only resources in AZs with an attachment subnet can reach the TGW. AWS suggests a small dedicated subnet (a /28) per AZ for attachments, with an open network ACL. Attachments created about a minute after the TGW, before it was Available, succeeded in testing.
- A route whose target isn't available, for example after its attachment was deleted, shows as `blackhole`; replace it with `replace-route` once a new attachment exists.
- `scripts/tgw_route_plan.py` derives every route from a spec of VPCs and route tables, refuses overlapping CIDRs and mislisted tables, checks that every VPC has an available attachment, never replaces a route that points elsewhere, and repairs blackholed ones:

```bash
python scripts/tgw_route_plan.py plan  --spec vpcs.json
python scripts/tgw_route_plan.py apply --spec vpcs.json --tgw tgw-0123456789abcdef0 --region us-east-1 --yes
```

```bash
aws ec2 create-transit-gateway --description edge-to-apps          # default association and propagation on
aws ec2 create-transit-gateway-vpc-attachment --transit-gateway-id TGW_ID --vpc-id VPC_ID \
  --subnet-ids SUBNET_AZ_A SUBNET_AZ_B                              # one subnet per AZ you use
aws ec2 create-route --route-table-id RTB_ID --destination-cidr-block OTHER_VPC_CIDR --transit-gateway-id TGW_ID
```

## Load balancer chains across VPCs

A public ALB in the edge VPC can front an app in the isolated VPC: public ALB, then an IP target group holding the internal NLB's private IPs (reached through the TGW), then an ALB-type target group on the NLB pointing at the internal ALB, then the app's IP targets.

| Hop | Target group | Why |
|---|---|---|
| Internet to edge VPC | Public ALB; type IP, HTTP:80, the NLB's private IPs as "other private IP address" | ALB targets can be IPs in another VPC reached through the TGW |
| TGW to apps VPC | Internal NLB; type ALB, TCP:80, the internal ALB | The NLB keeps one static private IP per AZ, which an IP target group can register. ALB IPs change |
| NLB to app | Internal ALB; type IP, the container port | ECS registers each task's IP |

- IP targets outside the load balancer's VPC need the `AvailabilityZone` field; an ALB treats it as `all` unless cross-zone load balancing is off, in which case it must name an AZ in the VPC. IP targets must come from the target group VPC's subnets or from 10.0.0.0/8, 100.64.0.0/10, 172.16.0.0/12 or 192.168.0.0/16; publicly routable addresses are refused.
- Find the NLB's IPs under EC2 Network interfaces: one ENI per AZ, described `ELB net/NAME/...`.
- An NLB with a security group filters like an instance. Its rules must allow the listener port from the edge VPC's range, because the public ALB's health checks arrive through the TGW. Give the NLB its security group at creation: one created without any can't get one later.
- An `alb` target group takes one ALB, over TCP, on a port that matches one of the ALB's listeners, in the same VPC and account; an ALB can sit behind at most two NLBs.
- A load balancer with no listener drops everything; the listener is what connects the chain.

```bash
aws elbv2 create-target-group --name nlb-ips --target-type ip --protocol HTTP --port 80 --vpc-id EDGE_VPC_ID
aws elbv2 register-targets --target-group-arn TG_ARN \
  --targets Id=10.1.1.10,Port=80,AvailabilityZone=all Id=10.1.2.10,Port=80,AvailabilityZone=all
aws elbv2 create-target-group --name internal-alb --target-type alb --protocol TCP --port 80 --vpc-id APPS_VPC_ID
aws elbv2 register-targets --target-group-arn TG_ARN --targets Id=INTERNAL_ALB_ARN
```

## VPC Lattice

A Lattice service network connects a client VPC (a Lambda proxy, say) to a service in a backend VPC without peering or a TGW.

- Associate the service with the service network, and the client VPC with it. Security groups on a service network VPC association (up to five, changeable later) control which clients in that VPC can reach the service network; the documented inbound rule is the VPC CIDR on the listener ports. VPCs reached through peering, a TGW, Direct Connect or VPN use a service network endpoint instead of an association. The clients' own groups must allow outbound to the Lattice prefix list on the listener ports if their egress is restricted.
- Target security groups allow the target port and the health check port from the VPC Lattice managed prefix lists (`com.amazonaws.REGION.vpc-lattice` and `com.amazonaws.REGION.ipv6.vpc-lattice`). The client's security group can't be the source in a target rule, because the traffic arrives from Lattice. The lists hold link-local addresses (169.254.171.0/24 is one) and non-routable public addresses, and each weighs 10 against the rules quota; reference the list rather than hard-coding a range. A rule from 169.254.0.0/16 was seen to work in testing, but the list is the documented source.
- The service DNS name (`SERVICE.ID.vpc-lattice-svcs.REGION.on.aws`) resolves to link-local addresses and works only from VPCs associated with the service network. A Lambda that calls it needs a VPC config in an associated VPC and the DNS name in its environment.
- Hand-registered IP targets are only as current as your last registration, and ECS gives a replacement task a new IP. Attach the service with `vpcLatticeConfigurations` (an ECS infrastructure role with `AmazonECSInfrastructureRolePolicyForVpcLattice`, the target group ARN and the task definition's port name), and ECS registers tasks and replaces ones that fail Lattice health checks.
- Set the target group health check path and port to the app's (for example `/api/health` on 5000); the default path fails on apps without a root route.

```python
lattice.create_service_network_service_association(serviceNetworkIdentifier=SN, serviceIdentifier=SVC)
lattice.create_service_network_vpc_association(serviceNetworkIdentifier=SN, vpcIdentifier=CLIENT_VPC,
                                               securityGroupIds=[CLIENT_SG])
lattice.create_service_network_vpc_association(serviceNetworkIdentifier=SN, vpcIdentifier=BACKEND_VPC,
                                               securityGroupIds=[TARGET_SG])
lattice.update_target_group(targetGroupIdentifier=TG, healthCheck={"enabled": True, "path": "/api/health",
                                                                    "port": 5000, "healthCheckIntervalSeconds": 30})
```

## Security groups with managed prefix lists

| Purpose | Rule |
|---|---|
| ALB reachable only through CloudFront | Listener port from `com.amazonaws.global.cloudfront.origin-facing` |
| Lattice to the target | Service port from `com.amazonaws.REGION.vpc-lattice` |

```python
ec2.authorize_security_group_ingress(GroupId=ALB_SG, IpPermissions=[{
    "IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "PrefixListIds": [{"PrefixListId": CF_ORIGIN_FACING_PL}]}])
ec2.revoke_security_group_ingress(GroupId=ALB_SG, IpPermissions=[{
    "IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
```

- A prefix list counts against the security group rules quota by its weight, not as one rule. The CloudFront origin-facing list weighs 55, which leaves 5 of the default 60 rules; using it in a route table needs a route quota increase first.
- In the console's source box, type `cloudfront` or `vpc-lattice` to find the lists, and pick the IPv4 one.
- A rule can't change type in place: `ModifySecurityGroupRules` keeps a CIDR rule a CIDR rule (`SecurityGroupRuleRequest` in the EC2 API reference). To move a source from a CIDR to a prefix list, revoke the old rule and authorize a new one; in the console, delete the row and add a new one.
- Run any check that calls the ALB directly before you lock it to CloudFront, then test through the distribution.

## ALB access logs and alarms

```json
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow",
  "Principal": {"Service": "logdelivery.elasticloadbalancing.amazonaws.com"},
  "Action": "s3:PutObject",
  "Resource": "arn:aws:s3:::BUCKET/PREFIX/AWSLogs/111122223333/*"}]}
```

- Use the log delivery service principal shown above. Regions available before August 2022 also accept a legacy policy that names the Region's Elastic Load Balancing account; it still works, but AWS recommends replacing it. Keep the load balancer's account ID in the resource path, so only its load balancers can write. Block Public Access can stay on, because a service principal isn't public.
- The bucket must be in the load balancer's Region, and its default encryption must be SSE-S3: access logs don't support SSE-KMS.
- The prefix can't contain `AWSLogs`. In testing, the console also refused a prefix that started or ended with `/`; pick the bucket with Browse S3, because typed text can end up as `s3://s3://...`.
- ELB writes `ELBAccessLogTestFile` when you enable logging; each node then delivers logs every 5 minutes under `AWSLogs/ACCOUNT/elasticloadbalancing/REGION/yyyy/mm/dd/`.

```python
elbv2.modify_load_balancer_attributes(LoadBalancerArn=ALB, Attributes=[
    {"Key": "access_logs.s3.enabled", "Value": "true"},
    {"Key": "access_logs.s3.bucket", "Value": BUCKET},
    {"Key": "access_logs.s3.prefix", "Value": "alb"}])
cw.put_metric_alarm(AlarmName="alb-high-latency", Namespace="AWS/ApplicationELB", MetricName="TargetResponseTime",
    Dimensions=[{"Name": "LoadBalancer", "Value": "app/NAME/ID"}], Statistic="Average", Period=60,
    EvaluationPeriods=2, DatapointsToAlarm=2, Threshold=2, ComparisonOperator="GreaterThanThreshold",
    AlarmActions=[TOPIC_ARN])
```

- The `LoadBalancer` dimension is the end of the ARN, `app/NAME/ID`, not the full ARN. ECS service alarms use `ClusterName` and `ServiceName`.
- Create alarms after traffic flows, so the metrics exist to pick from.
- Target group settings that ship with the console defaults and often need changing: the health check path, `stickiness.lb_cookie.duration_seconds` (86400 is one day), and `deregistration_delay.timeout_seconds` (0 to 3600, 300 s by default; 30 s suits short requests). Stickiness is off by default, and `lb_cookie` durations run from 1 s to 7 days.

## Console steps that trip people

- The endpoint subnet dropdown also offers public and database subnets. Choose one private subnet per AZ.
- The VPC console draws its forms in a same-origin iframe, and the policy box is an Ace editor. Set it with the existing instance (`document.querySelector('.ace_editor').env.editor.setValue(json, 1)`), then reload and read it back. `ace.edit(el)` builds a new, detached editor on top of the real one, so the form saves an empty value; on an S3 bucket policy that calls `DeleteBucketPolicy`.
- `#EndpointDetails:vpcEndpointId=...` and `#ModifyVpcEndpointPolicy:vpcEndpointId=...` open directly. A guessed page name lands on the VPC home page.
- Switch role runs on the AWS sign-in domain. Copy the end-user role's full name, suffix included, before you start.
- The Service Catalog product list doesn't refresh after Create product. Refresh before you assume it failed.
- When the EC2 console's security-group page doesn't load, the same page in the VPC console usually does. A VPC or S3 page that shows "Unable to load content" often loads from its list page or the other console host.
- Selecting an AZ, adding a tag or adding a target group expands the form, and "Add target group" on a listener form adds an empty row that blocks saving until removed.

## Doc sources

- Bedrock: bedrock/latest/userguide/vpc-interface-endpoints.html; ECR: AmazonECR/latest/userguide/vpc-endpoints.html
- SageMaker: sagemaker/latest/dg/interface-vpc-endpoint.html, notebook-interface-endpoint.html, studio-interface-endpoint.html, train-vpc.html
- IAM: IAM/latest/UserGuide/reference_policies_condition-single-vs-multi-valued-context-keys.html, reference_policies_elements_condition_operators.html, access_policies_testing-policies.html
- Service Catalog: servicecatalog/latest/adminguide/constraints-launch.html
- Transit Gateway: vpc/latest/tgw/how-transit-gateways-work.html, tgw-vpc-attachments.html, tgw-route-tables.html, tgw-best-design-practices.html
- Elastic Load Balancing: elasticloadbalancing/latest/application/target-group-register-targets.html, load-balancer-access-logs.html, enable-access-logging.html, load-balancer-cloudwatch-metrics.html, target-group-attributes.html; elasticloadbalancing/latest/network/application-load-balancer-target.html, load-balancer-security-groups.html
- VPC Lattice: vpc-lattice/latest/ug/security-groups.html, service-network-associations.html, service-networks.html; AmazonECS/latest/developerguide/ecs-vpc-lattice.html
- VPC: vpc/latest/userguide/working-with-aws-managed-prefix-lists.html, managed-prefix-lists.html; AmazonCloudFront/latest/DeveloperGuide/LocationsOfEdgeServers.html
