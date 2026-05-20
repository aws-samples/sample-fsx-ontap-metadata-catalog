# Data discovery: Find what's on your Amazon FSx for NetApp ONTAP volumes

Build a queryable catalog of every file on your FSx for NetApp ONTAP
volumes — paths, sizes, ages, extensions, top-level folders — into an
[Apache Iceberg](https://iceberg.apache.org/) table on
[Amazon S3 Tables](https://aws.amazon.com/s3/features/tables/) that
you can query from [Amazon Athena](https://aws.amazon.com/athena/),
[Amazon QuickSight](https://aws.amazon.com/quicksight/), or any
[Iceberg-compatible](https://iceberg.apache.org/multi-engine-support/)
engine. No data copy. No agent on the file system. Reads happen
against a read-only ONTAP snapshot, so live I/O is unaffected.

| What this answers | Sample query |
|---|---|
| Where is my capacity going? | [`top_100_largest_files.sql`](sql/canned/top_100_largest_files.sql) |
| What file types fill my volumes? | [`extension_distribution.sql`](sql/canned/extension_distribution.sql) |
| How much hasn't been touched in a year? | [`stale_large_files.sql`](sql/canned/stale_large_files.sql) |
| How is my data distributed by age? | [`file_count_by_age_bucket.sql`](sql/canned/file_count_by_age_bucket.sql) |
| Which folders are biggest? | [`top_folders_by_size.sql`](sql/canned/top_folders_by_size.sql) |
| What's the high-level inventory per volume? | [`per_volume_totals.sql`](sql/canned/per_volume_totals.sql) |

![Architecture diagram](docs/architecture.png)

## Quick start

If you already have the [prerequisites](#prerequisites) in place, you can
go from `git clone` to a deployed catalog in about five minutes.

### 1. Set up

Clone the repo and create the Python environment.

```bash
git clone https://github.com/aws-samples/sample-fsx-ontap-metadata-catalog.git
cd sample-fsx-ontap-metadata-catalog/cdk

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure

Copy the example config and **edit it for your environment** before
deploying. This step is required — `cdk deploy` will fail if the
config still has `REPLACE-WITH-YOUR-...` placeholders.

```bash
cp fsx-ontap-catalog-config.example.yaml fsx-ontap-catalog-config.yaml
$EDITOR fsx-ontap-catalog-config.yaml
```

See [Configuration](#configuration) below for what each field means
and the minimum set you need to fill in.

### 3. Deploy

Build the Lambda packages, bootstrap CDK (one-time per account/region),
and deploy.

```bash
# Build the Lambda packages (downloads pinned wheels)
../scripts/build_lambdas.sh

# Bootstrap CDK if you haven't already in this account/region.
# If you've never used CDK before, see "First time using CDK?" below.
cdk bootstrap aws://$(aws sts get-caller-identity --query Account --output text)/us-east-1

# Deploy the stack
cdk deploy
```

The first scan starts at the next schedule tick. To trigger one
immediately, see [Verifying the first scan](#verifying-the-first-scan).

## Prerequisites

You need an AWS account, a workstation with the standard tools, and
an FSx for NetApp ONTAP file system that the catalog can reach over
the network.

### Tools on your workstation

| Tool | Why |
|---|---|
| [AWS CLI](https://aws.amazon.com/cli/) v2, configured with credentials for your AWS account | Bootstrap CDK, create the Secrets Manager secret, attach S3 Access Points, inspect resources |
| [AWS CDK CLI](https://docs.aws.amazon.com/cdk/v2/guide/cli.html) v2 | Deploys the stack |
| Python 3.12 + `venv` | Runs the CDK app and the Lambda build script |

Verify them in one shot:

```bash
aws --version              # aws-cli/2.x...
cdk --version              # 2.x.x (build ...)
python3 --version          # Python 3.12.x
aws sts get-caller-identity   # confirms credentials work
```

### First time using CDK?

CDK is the AWS Cloud Development Kit — it lets us describe AWS
resources in code (Python, in this sample) and generates a
CloudFormation template that AWS deploys for you.

If `cdk --version` failed above, install it:

```bash
# Install Node.js 22+ (CDK is a Node.js package even when you write CDK in Python)
# macOS:    brew install node
# Linux:    follow https://nodejs.org/en/download
# Windows:  https://nodejs.org/en/download (Windows installer)

# Then install the CDK CLI globally
npm install -g aws-cdk

# And confirm
cdk --version
```

You also need to **bootstrap** CDK once per AWS account + region.
Bootstrapping creates a small CloudFormation stack called `CDKToolkit`
with the resources CDK needs to deploy your stacks: an S3 bucket for
asset uploads, an ECR repository, four IAM roles (lookup, file-asset
publish, image-asset publish, and the deploy execution role), and an
SSM parameter recording the bootstrap version. Run it once and forget
about it:

```bash
cdk bootstrap aws://$(aws sts get-caller-identity --query Account --output text)/us-east-1
```

By default, the deploy execution role created by bootstrap is granted
`AdministratorAccess`. That's fine for a sandbox account but most
organizations restrict it. If your org does, ask your cloud admin to
either bootstrap with a customer-managed permissions policy or use a
[CDK pipelines](https://docs.aws.amazon.com/cdk/v2/guide/cdk-pipeline.html)
deploy. See the [IAM permissions](#iam-permissions) section below for
what the role actually needs.

### IAM permissions

You need two distinct sets of permissions to deploy this sample:

**1. The user/role you run `cdk synth` and `cdk deploy` as** (your
workstation credentials). These permissions cover the synth-time
resolver lookups and triggering the CloudFormation deploy.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ResolverLookups",
      "Effect": "Allow",
      "Action": [
        "fsx:DescribeVolumes",
        "fsx:DescribeFileSystems",
        "fsx:DescribeStorageVirtualMachines",
        "fsx:DescribeS3AccessPointAttachments",
        "ec2:DescribeSubnets"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CDKAssumeRoles",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "arn:aws:iam::ACCOUNT_ID:role/cdk-*"
    },
    {
      "Sid": "CDKAssetStaging",
      "Effect": "Allow",
      "Action": [
        "s3:GetObject",
        "s3:PutObject",
        "s3:GetBucketLocation",
        "s3:ListBucket"
      ],
      "Resource": [
        "arn:aws:s3:::cdk-*",
        "arn:aws:s3:::cdk-*/*"
      ]
    },
    {
      "Sid": "CloudFormationDescribe",
      "Effect": "Allow",
      "Action": [
        "cloudformation:DescribeStacks",
        "cloudformation:GetTemplate",
        "cloudformation:DescribeStackEvents"
      ],
      "Resource": "*"
    },
    {
      "Sid": "SSMReadCDKBootstrapVersion",
      "Effect": "Allow",
      "Action": "ssm:GetParameter",
      "Resource": "arn:aws:ssm:*:ACCOUNT_ID:parameter/cdk-bootstrap/*"
    }
  ]
}
```

Replace `ACCOUNT_ID` with your AWS account ID. (You don't need full
`cloudformation:*` from your workstation — the deploy role assumed by
CDK does the create/update/delete.)

**2. The CDK deploy execution role** (created by `cdk bootstrap`,
named `cdk-<qualifier>-cfn-exec-role-*`). CloudFormation assumes this
role to actually create the resources in the stack. It needs:

- `iam:CreateRole`, `iam:AttachRolePolicy`, `iam:PutRolePolicy`,
  `iam:PassRole`, `iam:DeleteRole`, `iam:DeleteRolePolicy`,
  `iam:DetachRolePolicy`
- `lambda:CreateFunction`, `lambda:UpdateFunctionCode`,
  `lambda:UpdateFunctionConfiguration`, `lambda:DeleteFunction`,
  `lambda:GetFunction`, `lambda:AddPermission`,
  `lambda:RemovePermission`, `lambda:InvokeFunction`
- `s3:CreateBucket`, `s3:DeleteBucket`, `s3:PutBucketPolicy`,
  `s3:PutLifecycleConfiguration`, `s3:PutBucketTagging`,
  `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`
- `s3tables:CreateTableBucket`, `s3tables:DeleteTableBucket`,
  `s3tables:CreateNamespace`, `s3tables:DeleteNamespace`,
  `s3tables:CreateTable`, `s3tables:DeleteTable`,
  `s3tables:GetTableBucket`, `s3tables:GetNamespace`,
  `s3tables:GetTable`
- `states:CreateStateMachine`, `states:UpdateStateMachine`,
  `states:DeleteStateMachine`, `states:DescribeStateMachine`
- `events:PutRule`, `events:PutTargets`, `events:RemoveTargets`,
  `events:DeleteRule`, `events:DescribeRule`
- `cloudwatch:PutMetricAlarm`, `cloudwatch:DeleteAlarms`,
  `cloudwatch:DescribeAlarms`
- `logs:CreateLogGroup`, `logs:DeleteLogGroup`,
  `logs:PutRetentionPolicy`, `logs:DescribeLogGroups`
- `glue:CreateCatalog`, `glue:GetCatalog`, `glue:PassConnection`
  (via the Athena setup custom resource)
- `ec2:CreateSecurityGroup`, `ec2:DescribeSecurityGroups`,
  `ec2:DescribeVpcs`, `ec2:DescribeSubnets`,
  `ec2:CreateNetworkInterface`, `ec2:DeleteNetworkInterface`,
  `ec2:DescribeNetworkInterfaces` (for the VPC-attached snapshot
  Lambda's ENI lifecycle)

If your bootstrap was done with the default `AdministratorAccess`
policy on the execution role, you have nothing to do — all of the
above is already granted. If your bootstrap used a custom policy,
make sure these actions are covered.

### AWS resources you need

For each FSx for NetApp ONTAP volume you want to catalog:

1. **The volume must be mounted** (have a junction path). Required so
   an S3 Access Point can attach to it.
2. **An S3 Access Point attached to the volume.** This is what the
   catalog reads from. Create one with the
   [FSx CLI](https://docs.aws.amazon.com/fsx/latest/ONTAPGuide/create-access-points.html):
   ```bash
   aws fsx create-and-attach-s3-access-point \
     --name my-volume-ap \
     --type ONTAP \
     --ontap-configuration "VolumeId=fsvol-EXAMPLE,FileSystemIdentity={Type=UNIX,UnixUser={Name=root}}"
   ```
   This creates an **Internet-origin** S3 Access Point: still
   IAM-gated, but reachable from the Lambda service network without
   any VPC plumbing. That's what this sample needs out of the box —
   the worker Lambda is not VPC-attached and reaches S3 over the
   AWS backbone.

   The `UnixUser` (or `WindowsUser`) on `FileSystemIdentity` must
   have permission to traverse the directories you want cataloged.
   `root` is the simplest choice for a discovery use case. Use a
   restricted account if you only want a subset of the file system
   indexed.

   *(For stricter network isolation, see [Hardening: VPC-bound S3
   Access Points](#hardening-vpc-bound-s3-access-points) below.)*

You also need, **once per deployment**:

3. **A private VPC subnet** for the snapshot Lambda. The subnet must:
   - Be a **private subnet** — i.e., a subnet whose default route
     does *not* go directly to an Internet Gateway. Lambda ENIs in a
     VPC never receive a public IP, so a public subnet won't actually
     give the Lambda outbound internet access; only a NAT gateway or
     VPC endpoints do.
   - Have IP routing to each cataloged file system's ONTAP **cluster
     management endpoint** (same VPC as the file system, peered VPC,
     or routed via Transit Gateway), AND
   - Be able to reach **AWS Secrets Manager** to fetch the ONTAP
     password — either through a NAT gateway, or through an
     [AWS Secrets Manager interface VPC endpoint](https://docs.aws.amazon.com/secretsmanager/latest/userguide/vpc-endpoint-overview.html)
     attached to the same VPC.

   The other Lambdas (coordinator, worker, committer, athena_setup)
   are not VPC-attached and don't need any VPC connectivity.
4. **A security group** for the snapshot Lambda that allows outbound
   HTTPS (port 443) to the ONTAP management endpoints and to Secrets
   Manager. (FSx ONTAP REST runs on port 443; Secrets Manager is also
   port 443.)
5. **A Secrets Manager secret** holding the ONTAP admin credentials.
   The snapshot Lambda accepts the two common Secrets Manager
   formats:

   * **JSON object** with `username` and `password` keys (the default
     for FSx-console-managed credentials, Secrets Manager rotation
     lambdas, and most IaC patterns). Recommended:
     ```bash
     aws secretsmanager create-secret \
       --name fsx-creds/fsxadmin \
       --secret-string '{"username":"fsxadmin","password":"YOUR_FSXADMIN_PASSWORD"}'
     ```
   * **Plain string** — the entire secret value is the password. Useful
     for hand-created secrets:
     ```bash
     aws secretsmanager create-secret \
       --name fsx-creds/fsxadmin \
       --secret-string 'YOUR_FSXADMIN_PASSWORD'
     ```

   The Lambda extracts the `password` field if the secret parses as a
   JSON object with a `password` key; otherwise it treats the entire
   `SecretString` as the password. The username always comes from the
   `ontap_user` config field, regardless of which secret format you use.

   If multiple file systems use different admin passwords, you can
   create one secret per file system and reference each one
   per-volume in the config.

That's everything. The CDK stack creates the rest (S3 Tables bucket,
Iceberg table, staging bucket, Lambdas, IAM roles, EventBridge rules,
Step Functions state machine, CloudWatch alarm).

### Network reachability cheat sheet

If you're not sure which networking pieces apply to which Lambda:

| Lambda | Runs in | Outbound destinations | What you need |
|---|---|---|---|
| `snapshot` | Your private VPC subnet | ONTAP cluster mgmt endpoint (HTTPS:443), AWS Secrets Manager (HTTPS:443) | Subnet routes to ONTAP mgmt + Secrets Manager (NAT gateway *or* a Secrets Manager interface VPC endpoint); SG allows egress to both |
| `coordinator`, `worker` | Lambda service network (no VPC) | S3 Access Points (HTTPS:443), staging S3 bucket (HTTPS:443) | Nothing — uses the AWS backbone |
| `committer` | Lambda service network (no VPC) | Staging S3 bucket, S3 Tables (HTTPS:443) | Nothing — uses the AWS backbone |
| `athena_setup` | Lambda service network (no VPC) | AWS Glue (HTTPS:443) | Nothing — uses the AWS backbone |

### Hardening: VPC-bound S3 Access Points

If your security posture requires the S3 Access Points be reachable
only from inside your VPC (not from anywhere with valid IAM), you can
add `VpcConfiguration` to the S3AP creation:

```bash
aws fsx create-and-attach-s3-access-point \
  --name my-volume-ap \
  --type ONTAP \
  --ontap-configuration "VolumeId=fsvol-EXAMPLE,FileSystemIdentity={Type=UNIX,UnixUser={Name=root}}" \
  --s3-access-point "VpcConfiguration={VpcId=vpc-EXAMPLE}"
```

If you do this, the worker and coordinator Lambdas also have to run
inside the same VPC so their requests originate from it, and the VPC
needs an [S3 Gateway VPC endpoint](https://docs.aws.amazon.com/vpc/latest/privatelink/vpc-endpoints-s3.html)
(free) so the workers can reach S3 over the private network. To
enable this, edit `cdk/cdk/catalog_stack.py` and add `vpc=`,
`vpc_subnets=`, and `security_groups=` to the `WorkerLambda` and
`CoordinatorLambda` definitions (mirror the snapshot Lambda's
configuration). The committer Lambda does not need to be VPC-attached
because it talks only to S3 Tables and the staging bucket, which are
not VPC-bound.

## Configuration

`cdk/fsx-ontap-catalog-config.yaml` is the only file you edit. Start
from the [example](cdk/fsx-ontap-catalog-config.example.yaml). The
required fields are:

```yaml
catalog:
  region: us-east-1                         # the AWS region you're deploying to
  vpc_subnet_id: subnet-EXAMPLE             # private subnet the snapshot Lambda attaches to
  vpc_security_group_id: sg-EXAMPLE         # SG with HTTPS:443 egress to ONTAP
  ontap_secret_id: fsx-creds/fsxadmin       # Secrets Manager secret name
  ontap_user: fsxadmin                      # ONTAP admin username

volumes:
  - volume_id: fsvol-EXAMPLE
    schedule: "rate(1 hour)"                # any EventBridge schedule expression
```

The CDK app fills in everything else — file system ID, SVM, ONTAP
management endpoint, S3 Access Point alias — by calling
`fsx:DescribeVolumes`, `fsx:DescribeFileSystems`,
`fsx:DescribeStorageVirtualMachines`, and
`fsx:DescribeS3AccessPointAttachments` at synth time. So you only
have to know your volume IDs, your VPC pieces, and your secret name.

### Adding more volumes

Append to the `volumes:` list and `cdk deploy`. Each entry becomes a
dedicated EventBridge rule that triggers the same shared state
machine. Volumes can come from any combination of FSx file systems
and SVMs, including across SVMs with different admin passwords:

```yaml
volumes:
  - volume_id: fsvol-aaaaaaaaaaaaaaaaa     # uses the catalog-level default secret
    schedule: "rate(1 hour)"

  - volume_id: fsvol-bbbbbbbbbbbbbbbbb     # different file system, different secret
    schedule: "rate(6 hours)"
    ontap_secret_id: another-fs/fsxadmin
    ontap_user: fsxadmin
```

The snapshot Lambda's IAM policy automatically grants
`secretsmanager:GetSecretValue` on the union of every secret
referenced by any configured volume.

### Network constraint

The snapshot Lambda attaches to the **single subnet** you set as
`vpc_subnet_id`. Every cataloged file system's ONTAP management
endpoint must be reachable from that subnet. For file systems whose
endpoints can't be reached from one subnet — for example, file
systems in a different AWS account whose VPCs are not peered —
deploy this sample separately in each network boundary, using a
different `catalog.name` per deployment.

### Tuning

| Field | Default | Effect |
|---|---|---|
| `catalog.name` | `fsx-ontap-metadata-catalog` | S3 Tables bucket name (must be unique in your account/region) |
| `catalog.retain_snapshots` | `7` | Number of automated `fsx-ontap-catalog-*` **ONTAP** snapshots kept per volume; older ones are pruned at the end of each scan. This controls *only* the ONTAP-side snapshot retention — it does not affect the catalog itself. |
| (catalog table partitions) | n/a | The Iceberg catalog keeps every scan's `dt` partition indefinitely so you can query both the current volume state and historical trends. There is no built-in catalog-side retention; if you need one, run `DELETE FROM catalog.files WHERE dt < ...` from Athena on a schedule, or set up [S3 Tables snapshot expiration](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-tables-table-maintenance.html) on the table. |
| `catalog.log_retention_days` | `30` | CloudWatch retention for Lambda + state machine log groups (must be a [supported `RetentionDays` value](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_logs/RetentionDays.html)) |
| `volumes[].max_workers` | `16` | Step Functions Map state max-concurrency for the parallel listing Lambdas |
| `volumes[].schedule` | `"rate(1 hour)"` | EventBridge `rate(...)` or `cron(...)` expression |

## Verifying the first scan

```bash
aws stepfunctions start-execution \
  --state-machine-arn "$(aws stepfunctions list-state-machines \
      --query 'stateMachines[?name==`fsx-ontap-catalog-scan`].stateMachineArn | [0]' \
      --output text)" \
  --input "$(aws events list-rules \
      --name-prefix fsx-ontap-catalog- \
      --query 'Rules[0]' | aws events list-targets-by-rule \
        --rule "$(aws events list-rules --name-prefix fsx-ontap-catalog- \
          --query 'Rules[0].Name' --output text)" \
        --query 'Targets[0].Input' --output text)"
```

Or open the console and click **Start execution** on the
`fsx-ontap-catalog-scan` state machine using the input that
EventBridge would send (visible on the rule's target).

You should see, in order:

1. **CreateSnapshot** — completes in seconds; produces an ONTAP
   snapshot named `fsx-ontap-catalog-<timestamp>`.
2. **Coordinate** — completes in seconds; lists the volume's
   top-level directories.
3. **WorkerMap** — runs N parallel Lambdas (N = `min(max_workers,
   number-of-top-level-folders)`); each writes a per-worker Parquet
   file to the staging bucket.
4. **Commit** — single Lambda; merges the Parquet files into an
   atomic Iceberg snapshot.
5. **Cleanup** — prunes old `fsx-ontap-catalog-*` snapshots beyond
   the retention.

A 100-million-file volume completes end-to-end in roughly 10–20
minutes the first time, depending on the throughput tier of the file
system and the directory shape. Subsequent scans replace the day's
partition idempotently.

If a step fails, the state machine still runs Cleanup so you don't
leave snapshots behind, and the
`fsx-ontap-catalog-scan-failure` CloudWatch alarm fires.

## Querying the catalog

The federated catalog appears as `s3tablescatalog/<your catalog name>`
in the Athena data source picker. Default catalog name is
`fsx-ontap-metadata-catalog`.

```sql
-- High-level inventory across all cataloged volumes
SELECT volume_name,
       COUNT(*)                       AS file_count,
       ROUND(SUM(size_bytes)/POWER(1024, 4), 3) AS total_tib
FROM   "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE  dt = CURRENT_DATE
GROUP BY volume_name
ORDER BY total_tib DESC;
```

Six starter queries ship in [`sql/canned/`](sql/canned/) (covering
the questions in the table at the top). Open them in the Athena
console, replace `<your catalog name>` if you customized it, run.

## Cost

This is sample code; we don't publish a SLA cost estimate. The cost
profile per scan is dominated by:

- **AWS Lambda** invocations and duration (snapshot + coordinator + N
  worker invocations + committer + cleanup, typically a few seconds
  to a few minutes each).
- **S3 Access Point** GET/LIST API calls against the volume snapshot.
- **Amazon S3 Tables** storage for the Iceberg metadata + data files.
- **Amazon S3** storage for the staging bucket — this is ephemeral
  and a 7-day lifecycle rule cleans up any stragglers.
- **Amazon CloudWatch Logs** for Lambda + state machine logs at the
  retention you configure (`catalog.log_retention_days`).
- **AWS Step Functions** state transitions per scan.
- **Amazon Athena** per-query data scanned against the catalog table.

A small file system (low millions of files) scanned hourly typically
costs well under \$10/month at default settings. Disable the schedule
or lower its frequency if you don't need hourly catalogs.

## Cleanup

```bash
cd cdk && cdk destroy
```

`cdk destroy` removes the stack but **retains** the S3 Tables bucket
that holds the catalog data. Delete it manually if you don't want
the data:

```bash
aws s3tables delete-table-bucket \
  --table-bucket-arn arn:aws:s3tables:<region>:<account>:bucket/fsx-ontap-metadata-catalog
```

## Architecture

A scheduled [Amazon EventBridge](https://aws.amazon.com/eventbridge/)
rule starts an [AWS Step Functions](https://aws.amazon.com/step-functions/)
state machine for each cataloged volume. The state machine:

1. Calls the **snapshot Lambda** to create a fresh ONTAP snapshot.
2. Calls the **coordinator Lambda** to plan worker batches by listing
   the snapshot's top-level prefixes via the volume's S3 Access Point.
3. Fans out N **worker Lambdas** in parallel, each listing one
   subtree and writing per-worker [Parquet](https://parquet.apache.org/)
   files to a staging S3 bucket.
4. Calls a single **committer Lambda** that merges all worker output
   into one atomic Iceberg snapshot of the catalog table.
5. Calls the snapshot Lambda again to prune older
   `fsx-ontap-catalog-*` snapshots beyond `retain_snapshots`.

A one-time [CloudFormation custom resource](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/template-custom-resources.html)
provisions the `s3tablescatalog` federated Glue catalog with
`IAM_ALLOWED_PRINCIPALS` permissions so Athena can query the table
without a separate Lake Formation grant.

The state machine logs every event to a dedicated CloudWatch log
group (`Level=ALL`, `IncludeExecutionData=True`) and emits AWS X-Ray
traces, so you can audit any scan execution end-to-end.

## Project structure

```
.
├── cdk/                                Python CDK app
│   ├── app.py                          Stack instantiation
│   ├── cdk/
│   │   ├── catalog_stack.py            All AWS resources
│   │   └── resolver.py                 Synth-time AWS API lookups
│   ├── fsx-ontap-catalog-config.example.yaml   Configuration template
│   ├── requirements.txt                Pinned runtime dependencies
│   ├── requirements-dev.txt            Pinned dev dependencies
│   └── tests/unit/test_stacks.py       CDK synth unit tests
├── lambda/                             Lambda function source
│   ├── snapshot/                       Create/cleanup ONTAP snapshots
│   ├── coordinator/                    Plan worker batches
│   ├── worker/                         Parallel S3 Access Point listing → Parquet
│   ├── committer/                      Atomic Iceberg commit
│   └── athena_setup/                   One-time federated-catalog setup
├── scripts/
│   └── build_lambdas.sh                Build Lambda deployment packages
├── sql/canned/                         Starter Athena queries
└── docs/architecture.png               Architecture diagram
```

## Tests

```bash
cd cdk && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest tests/unit/ -q
```

The unit tests are CDK synth assertions covering resource counts,
IAM policies, environment-variable wiring, state-machine definition,
state-machine logging + tracing, staging-bucket SSL enforcement, and
multi-file-system EventBridge target inputs. Run them before any
`cdk deploy` to catch regressions.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `cdk: command not found` | CDK CLI not installed | See [First time using CDK?](#first-time-using-cdk) |
| `cdk bootstrap` fails with `AccessDenied` on `iam:CreateRole` / `s3:CreateBucket` / `cloudformation:CreateStack` | Your workstation credentials don't have the permissions bootstrap needs | Have a cloud admin run `cdk bootstrap` once for your account/region, or grant the bootstrap-required permissions to your role |
| `cdk synth` fails with `AccessDeniedException` calling `fsx:DescribeVolumes` | Your workstation credentials don't have read access to FSx | Grant the resolver permissions in [IAM permissions](#iam-permissions) |
| `cdk deploy` fails inside CloudFormation with `User: ... is not authorized to perform: <action>` | The CDK execution role created by bootstrap doesn't have the action | If bootstrap used the default `AdministratorAccess` policy you shouldn't see this; if your org uses a custom policy, add the missing action (see [IAM permissions](#iam-permissions)) |
| `cdk synth` fails with `botocore.errorfactory.VolumeNotFound` | A `volume_id` in your config doesn't exist or is in a different region than `catalog.region` | Confirm `aws fsx describe-volumes --volume-ids <id> --region <region>` works; correct the config |
| `cdk synth` fails with `No S3 Access Point attached to volume <id>` | The volume needs an attached S3 Access Point | Create one (see [Prerequisites](#prerequisites)) |
| Worker Lambda raises `AccessDenied` calling `s3:ListBucket` on the access point | The S3 Access Point was created with `VpcConfiguration={VpcId=...}` (VPC-bound) but the worker Lambda is not in that VPC | Either recreate the S3AP without `VpcConfiguration` (Internet-origin), or follow [Hardening: VPC-bound S3 Access Points](#hardening-vpc-bound-s3-access-points) to put the worker in the VPC and add an S3 Gateway VPC endpoint |
| Snapshot Lambda times out | Snapshot Lambda's subnet can't reach the ONTAP cluster management endpoint *or* AWS Secrets Manager, or the security group blocks outbound HTTPS:443 | `aws ec2 describe-subnets --subnet-ids <id>` to confirm route to the ONTAP mgmt IP, and confirm the subnet has Secrets Manager reachability (NAT gateway or interface VPC endpoint). Check the SG allows egress on TCP 443 to both. |
| Snapshot Lambda raises `urllib.error.HTTPError: HTTP Error 401: Unauthorized` calling ONTAP REST | The Secrets Manager secret value isn't being parsed correctly (typically: secret is in some format the Lambda doesn't recognize, or the password itself is wrong) | Confirm the secret value is either a plain-string password *or* a JSON object with a `password` key. Verify with `aws secretsmanager get-secret-value --secret-id <name> --query SecretString --output text`. Confirm `ontap_user` in the config matches the username on the ONTAP cluster. |
| Snapshot Lambda raises `RuntimeError: No ONTAP volume named X in SVM Y` | The configured volume name and SVM don't both exist on the cluster (e.g., volume was renamed in ONTAP after the FSx record was created) | Reconcile the FSx volume with what's visible from `vserver show` / `volume show` on the ONTAP CLI |
| Athena query says `No table found` | First scan hasn't completed yet, or you're filtering with `WHERE dt = CURRENT_DATE` and your scan ran on a previous UTC date | Wait for the first scan, then check `MAX(dt)` from the catalog table |
| Committer Lambda times out on a very large volume | The 600s default isn't enough for the Parquet merge | Increase the committer Lambda's `timeout` in `catalog_stack.py` and redeploy |

## Security

This is sample code, provided as-is for educational and reference
purposes. **It should not be deployed to a production environment
without additional security testing**, including but not limited to a
review of the items below. The code is provided without warranty of
any kind.

Before deploying to a production environment, review:

- **IAM policies** in `cdk/cdk/catalog_stack.py` to ensure they grant
  the minimum permissions appropriate for your environment. The
  committer's `s3tables` policy is already scoped to read+write+commit;
  destructive admin actions (`DeleteTable`, etc.) are explicitly
  excluded.
- **Network configuration**. The snapshot Lambda attaches to a single
  subnet and security group you provide. Confirm those policies match
  your isolation requirements.
- **Credential handling**. The snapshot Lambda fetches the ONTAP
  password from Secrets Manager on each invocation. The fetched
  password is held only in the Lambda's memory for the duration of
  the call. The synth-time resolver and the runtime Lambda log lines
  do not include the secret identifier or the admin username.
- **TLS verification**. The snapshot Lambda disables TLS certificate
  verification for ONTAP REST calls because FSx for NetApp ONTAP
  presents a self-signed certificate on the cluster management
  endpoint. The endpoint is reachable only from inside the VPC.
- **State machine logs**. With `Level=ALL` and
  `IncludeExecutionData=True`, the CloudWatch log group captures the
  full state machine input — which includes the configured ONTAP
  secret identifier and admin username (the password itself is
  never in the input). Apply a more restrictive log group access
  policy if those identifiers are sensitive in your environment.

To report a security issue, follow the AWS Security
[vulnerability reporting process](https://aws.amazon.com/security/vulnerability-reporting/).
**Do not open a public GitHub issue for security vulnerabilities.**

## License

This sample is licensed under the [MIT-0 License](LICENSE).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.
