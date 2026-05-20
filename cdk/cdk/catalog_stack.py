"""FSx ONTAP metadata catalog stack — single consolidated stack.

Deploys:
  - S3 Tables bucket + namespace + Iceberg `files` table
  - Athena federated-catalog registration (custom resource)
  - Staging S3 bucket (worker→committer Parquet handoff)
  - IAM roles (snapshot, coordinator, worker, committer)
  - 5 FSx ONTAP catalog Lambda functions + 1 Athena setup Lambda
  - One shared Step Functions state machine (volume-agnostic — reads
    volume_name/s3ap_alias/svm_id/max_workers from the state input)
  - One EventBridge rule per volume (each rule invokes the shared
    state machine with the volume's specific payload as input)
  - One shared CloudWatch alarm on the state machine's failure metric

This design is intentionally flat. Earlier versions used a
per-volume CloudFormation stack, which does not scale past a couple
hundred volumes because of CFN stack quotas and operator cognitive
load. The consolidated design adds a single AWS::Events::Rule per
volume (plus a handful of shared resources), so a single deployment
comfortably handles several hundred volumes before the per-stack
resource cap matters.
"""
import pathlib

from aws_cdk import (
    Stack,
    Duration,
    RemovalPolicy,
    CustomResource,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_ec2 as ec2,
    aws_s3 as s3,
    aws_s3tables as s3tables,
    aws_stepfunctions as sfn,
    aws_stepfunctions_tasks as tasks,
    aws_events as events,
    aws_events_targets as targets,
    aws_cloudwatch as cw,
    aws_logs as logs,
    custom_resources as cr,
)
from constructs import Construct

# cdk_nag is an optional development-time aspect (see cdk/scanner_synth.py).
# We import NagSuppressions lazily so the published package never hard-depends
# on cdk_nag — `cdk synth` for a real deployment doesn't need it.
try:
    from cdk_nag import NagSuppressions  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    NagSuppressions = None  # type: ignore[assignment,misc]

BUILD_ROOT = pathlib.Path(__file__).parent.parent / ".build"

# Map config-supplied integer log_retention_days values to the
# CloudWatch RetentionDays enum that CDK requires. Customers can pick
# any integer that matches one of these supported values; anything
# else falls back to ONE_MONTH.
_LOG_RETENTION_LOOKUP = {
    1: logs.RetentionDays.ONE_DAY,
    3: logs.RetentionDays.THREE_DAYS,
    5: logs.RetentionDays.FIVE_DAYS,
    7: logs.RetentionDays.ONE_WEEK,
    14: logs.RetentionDays.TWO_WEEKS,
    30: logs.RetentionDays.ONE_MONTH,
    60: logs.RetentionDays.TWO_MONTHS,
    90: logs.RetentionDays.THREE_MONTHS,
    120: logs.RetentionDays.FOUR_MONTHS,
    150: logs.RetentionDays.FIVE_MONTHS,
    180: logs.RetentionDays.SIX_MONTHS,
    365: logs.RetentionDays.ONE_YEAR,
    400: logs.RetentionDays.THIRTEEN_MONTHS,
    545: logs.RetentionDays.EIGHTEEN_MONTHS,
    731: logs.RetentionDays.TWO_YEARS,
    1827: logs.RetentionDays.FIVE_YEARS,
    3653: logs.RetentionDays.TEN_YEARS,
}

# Iceberg schema for the files table — matches the data model in
# docs/DESIGN.md. Column order matters for query compat.
FILES_TABLE_SCHEMA = {
    "fields": [
        {"name": "volume_name",   "type": "string",    "required": True},
        {"name": "dt",            "type": "date",      "required": True},
        {"name": "snapshot_name", "type": "string",    "required": True},
        {"name": "path",          "type": "string",    "required": True},
        {"name": "parent_dir",    "type": "string",    "required": False},
        {"name": "name",          "type": "string",    "required": False},
        {"name": "extension",     "type": "string",    "required": False},
        {"name": "top_folder",    "type": "string",    "required": False},
        {"name": "depth",         "type": "int",       "required": False},
        {"name": "size_bytes",    "type": "long",      "required": False},
        {"name": "mtime",         "type": "timestamp", "required": False},
        {"name": "etag",          "type": "string",    "required": False},
        {"name": "storage_class", "type": "string",    "required": False},
        {"name": "age_days",      "type": "int",       "required": False},
    ]
}


class CatalogStack(Stack):
    def __init__(self, scope: Construct, stack_id: str,
                 *, catalog_config: dict, volumes: list, **kwargs):
        super().__init__(scope, stack_id, **kwargs)
        config = catalog_config
        region = config.get("region", "us-east-1")
        account = self.account

        vpc_subnet_id = config["vpc_subnet_id"]
        vpc_sg_id = config["vpc_security_group_id"]
        namespace_name = config.get("namespace", "catalog")
        table_name = config.get("table_name", "files")
        catalog_name = config.get("name", "fsx-ontap-metadata-catalog")
        default_retain = config.get("retain_snapshots", 7)
        self._log_retention_days = config.get("log_retention_days", 30)

        # Collect the union of all configured ONTAP secret ARNs so the
        # snapshot Lambda can reach credentials for every volume's
        # parent file system. Each volume's resolver fills in
        # ontap_secret_id with either an override or the catalog default.
        ontap_secret_ids = sorted({v["ontap_secret_id"] for v in volumes})

        # =============================================================
        # Section 1: S3 Tables bucket + namespace + Iceberg files table
        # =============================================================
        tb = s3tables.CfnTableBucket(
            self, "TableBucket",
            table_bucket_name=catalog_name,
        )
        table_bucket_arn = tb.attr_table_bucket_arn

        ns = s3tables.CfnNamespace(
            self, "Namespace",
            namespace=namespace_name,
            table_bucket_arn=table_bucket_arn,
        )
        ns.add_dependency(tb)

        files_table = s3tables.CfnTable(
            self, "FilesTable",
            table_name=table_name,
            namespace=namespace_name,
            table_bucket_arn=table_bucket_arn,
            open_table_format="ICEBERG",
            iceberg_metadata=s3tables.CfnTable.IcebergMetadataProperty(
                iceberg_schema=s3tables.CfnTable.IcebergSchemaProperty(
                    schema_field_list=[
                        s3tables.CfnTable.SchemaFieldProperty(
                            name=f["name"],
                            type=f["type"],
                            required=f.get("required", False),
                        )
                        for f in FILES_TABLE_SCHEMA["fields"]
                    ],
                ),
            ),
        )
        files_table.add_dependency(ns)
        self.table_bucket_arn = table_bucket_arn

        # =============================================================
        # Section 2: Athena federated catalog registration
        # =============================================================
        athena_setup_role = iam.Role(
            self, "AthenaSetupRole",
            role_name="fsx-ontap-catalog-athena-setup-role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"),
            ],
        )
        athena_setup_role.add_to_policy(iam.PolicyStatement(
            actions=[
                "glue:GetCatalog",
                "glue:CreateCatalog",
                "glue:PassConnection",
            ],
            resources=["*"],
        ))

        athena_setup_fn = _lambda.Function(
            self, "AthenaSetupLambda",
            function_name="fsx-ontap-catalog-athena-setup",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(str(BUILD_ROOT / "athena_setup")),
            role=athena_setup_role,
            timeout=Duration.seconds(60),
            memory_size=256,
            log_group=self._log_group("AthenaSetupLogGroup", "fsx-ontap-catalog-athena-setup"),
        )

        provider = cr.Provider(
            self, "AthenaSetupProvider",
            on_event_handler=athena_setup_fn,
        )

        CustomResource(
            self, "AthenaSetup",
            service_token=provider.service_token,
            properties={
                "Region": region,
                "AccountId": account,
                # Bump this string to force the CR to re-run on deploy
                "Version": "2",
            },
        )

        # =============================================================
        # Section 3: Staging bucket (worker→committer Parquet handoff)
        # Ephemeral: each scan writes and then deletes its own files,
        # plus a 7-day lifecycle rule cleans up any stragglers. Safe to
        # auto-delete on stack teardown so that a subsequent deploy
        # doesn't conflict with a retained bucket.
        # =============================================================
        staging_bucket = s3.Bucket(
            self, "StagingBucket",
            bucket_name=f"fsx-ontap-catalog-staging-{account}",
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            # Reject any non-TLS request to this bucket; cdk_nag rule
            # AwsSolutions-S10 expects a deny-without-SSL bucket policy.
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(
                id="expire-stale-staging",
                expiration=Duration.days(7),
                abort_incomplete_multipart_upload_after=Duration.days(1),
            )],
        )
        self.staging_bucket = staging_bucket

        # =============================================================
        # Section 4: Shared IAM helpers + Lambda functions
        # =============================================================
        basic = iam.ManagedPolicy.from_aws_managed_policy_name(
            "service-role/AWSLambdaBasicExecutionRole")
        vpc_managed = iam.ManagedPolicy.from_aws_managed_policy_name(
            "service-role/AWSLambdaVPCAccessExecutionRole")

        s3ap_list_policy = iam.PolicyStatement(
            actions=["s3:ListBucket", "s3:GetObject"],
            resources=[
                f"arn:aws:s3:{region}:{account}:accesspoint/*",
                f"arn:aws:s3:{region}:{account}:accesspoint/*/object/*",
            ],
        )
        s3tables_policy = iam.PolicyStatement(
            # Scoped to the actions PyIceberg's REST catalog needs for
            # read + delete + append on this catalog. Avoids the
            # destructive admin actions (DeleteTable, DeleteTableBucket,
            # DeleteNamespace) that the committer never invokes.
            actions=[
                "s3tables:GetTableBucket",
                "s3tables:GetNamespace",
                "s3tables:GetTable",
                "s3tables:GetTableMetadataLocation",
                "s3tables:UpdateTableMetadataLocation",
                "s3tables:GetTableData",
                "s3tables:PutTableData",
            ],
            resources=[table_bucket_arn, f"{table_bucket_arn}/table/*"],
        )

        # -- Snapshot (VPC-attached; calls ONTAP REST) --
        snapshot_role = iam.Role(
            self, "SnapshotRole",
            role_name="fsx-ontap-catalog-snapshot-role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[basic, vpc_managed],
        )
        snapshot_role.add_to_policy(iam.PolicyStatement(
            actions=["secretsmanager:GetSecretValue"],
            resources=[
                f"arn:aws:secretsmanager:{region}:{account}:secret:{sid}*"
                for sid in ontap_secret_ids
            ] or ["arn:aws:secretsmanager:*:*:secret:nonexistent-placeholder"],
        ))

        vpc = ec2.Vpc.from_vpc_attributes(
            self, "Vpc",
            vpc_id=config["vpc_id"],
            availability_zones=[config["availability_zone"]],
        )
        sg = ec2.SecurityGroup.from_security_group_id(
            self, "SnapshotSg", vpc_sg_id, mutable=False)
        subnet = ec2.Subnet.from_subnet_id(self, "SnapshotSubnet", vpc_subnet_id)

        self.snapshot_fn = _lambda.Function(
            self, "SnapshotLambda",
            function_name="fsx-ontap-catalog-snapshot",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(str(BUILD_ROOT / "snapshot")),
            role=snapshot_role,
            timeout=Duration.seconds(120),
            memory_size=256,
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=[subnet]),
            security_groups=[sg],
            log_group=self._log_group("SnapshotLogGroup", "fsx-ontap-catalog-snapshot"),
        )

        # -- Coordinator (plans work) --
        coordinator_role = iam.Role(
            self, "CoordinatorRole",
            role_name="fsx-ontap-catalog-coordinator-role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[basic],
        )
        coordinator_role.add_to_policy(s3ap_list_policy)

        self.coordinator_fn = _lambda.Function(
            self, "CoordinatorLambda",
            function_name="fsx-ontap-catalog-coordinator",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(str(BUILD_ROOT / "coordinator")),
            role=coordinator_role,
            timeout=Duration.seconds(120),
            memory_size=256,
            log_group=self._log_group("CoordinatorLogGroup", "fsx-ontap-catalog-coordinator"),
        )

        # -- Worker (lists prefixes, writes Parquet to staging) --
        worker_role = iam.Role(
            self, "WorkerRole",
            role_name="fsx-ontap-catalog-worker-role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[basic],
        )
        worker_role.add_to_policy(s3ap_list_policy)
        staging_bucket.grant_read_write(worker_role)

        self.worker_fn = _lambda.Function(
            self, "WorkerLambda",
            function_name="fsx-ontap-catalog-worker",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(str(BUILD_ROOT / "worker")),
            role=worker_role,
            timeout=Duration.seconds(600),
            memory_size=1024,
            environment={
                "STAGING_BUCKET": staging_bucket.bucket_name,
            },
            log_group=self._log_group("WorkerLogGroup", "fsx-ontap-catalog-worker"),
        )

        # -- Committer (reads all worker Parquet, atomic Iceberg commit) --
        committer_role = iam.Role(
            self, "CommitterRole",
            role_name="fsx-ontap-catalog-committer-role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[basic],
        )
        committer_role.add_to_policy(s3tables_policy)
        staging_bucket.grant_read_write(committer_role)

        self.committer_fn = _lambda.Function(
            self, "CommitterLambda",
            function_name="fsx-ontap-catalog-committer",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(str(BUILD_ROOT / "committer")),
            role=committer_role,
            timeout=Duration.seconds(600),
            memory_size=2048,
            environment={
                "TABLE_BUCKET_ARN": table_bucket_arn,
                "NAMESPACE": namespace_name,
                "TABLE_NAME": table_name,
                "STAGING_BUCKET": staging_bucket.bucket_name,
            },
            log_group=self._log_group("CommitterLogGroup", "fsx-ontap-catalog-committer"),
        )

        # =============================================================
        # Section 5: Shared state machine
        # Volume-agnostic: reads $.volume_name, $.s3ap_alias, $.svm_id,
        # $.max_workers, $.retain_count from the execution input.
        # =============================================================

        # 1. CreateSnapshot — volume_name, svm_id, and ONTAP context come from input
        create_snap = tasks.LambdaInvoke(
            self, "CreateSnapshot",
            lambda_function=self.snapshot_fn,
            payload=sfn.TaskInput.from_object({
                "action": "create",
                "volume_name.$": "$.volume_name",
                "svm_id.$": "$.svm_id",
                "svm_name.$": "$.svm_name",
                "ontap_mgmt_ip.$": "$.ontap_mgmt_ip",
                # JSONPath references below pull values from state input.
                "ontap_secret_id.$": "$.ontap_secret_id",  # nosec B105
                "ontap_user.$": "$.ontap_user",
            }),
            result_path="$.snapshot",
            result_selector={
                "snapshot_name.$": "$.Payload.snapshot_name",
                "snapshot_uuid.$": "$.Payload.snapshot_uuid",
                "volume_uuid.$": "$.Payload.volume_uuid",
            },
            retry_on_service_exceptions=True,
        )

        # 2. Coordinate (plan batches)
        coordinate = tasks.LambdaInvoke(
            self, "Coordinate",
            lambda_function=self.coordinator_fn,
            payload=sfn.TaskInput.from_object({
                "volume_name.$": "$.volume_name",
                "snapshot_name.$": "$.snapshot.snapshot_name",
                "s3ap_alias.$": "$.s3ap_alias",
                "max_workers.$": "$.max_workers",
            }),
            result_path="$.plan",
            result_selector={
                "scan_id.$": "$.Payload.scan_id",
                "scan_date.$": "$.Payload.scan_date",
                "batches.$": "$.Payload.batches",
            },
        )

        # 3. Map state over batches → worker per batch
        worker_invoke = tasks.LambdaInvoke(
            self, "WorkerInvoke",
            lambda_function=self.worker_fn,
            payload=sfn.TaskInput.from_object({
                "scan_id.$": "$.scan_id",
                "scan_date.$": "$.scan_date",
                "volume_name.$": "$.volume_name",
                "snapshot_name.$": "$.snapshot_name",
                "s3ap_alias.$": "$.s3ap_alias",
                "worker_id.$": "$.worker_id",
                "prefixes.$": "$.prefixes",
            }),
            result_selector={
                "worker_id.$": "$.Payload.worker_id",
                "rows.$": "$.Payload.rows",
                "parquet_key.$": "$.Payload.parquet_key",
                "list_ms.$": "$.Payload.list_ms",
            },
        )

        map_state = sfn.Map(
            self, "WorkerMap",
            items_path=sfn.JsonPath.string_at("$.plan.batches"),
            max_concurrency_path=sfn.JsonPath.string_at("$.max_workers"),
            item_selector={
                "scan_id.$": "$.plan.scan_id",
                "scan_date.$": "$.plan.scan_date",
                "volume_name.$": "$.volume_name",
                "snapshot_name.$": "$.snapshot.snapshot_name",
                "s3ap_alias.$": "$.s3ap_alias",
                "worker_id.$": "$$.Map.Item.Value.worker_id",
                "prefixes.$": "$$.Map.Item.Value.prefixes",
            },
            result_path="$.worker_results",
        )
        map_state.item_processor(worker_invoke)

        # 4. Commit
        commit = tasks.LambdaInvoke(
            self, "Commit",
            lambda_function=self.committer_fn,
            payload=sfn.TaskInput.from_object({
                "scan_id.$": "$.plan.scan_id",
                "scan_date.$": "$.plan.scan_date",
                "volume_name.$": "$.volume_name",
                "snapshot_name.$": "$.snapshot.snapshot_name",
                "worker_results.$": "$.worker_results",
            }),
            result_path="$.commit",
            result_selector={
                "rows_committed.$": "$.Payload.rows_committed",
                "files_merged.$": "$.Payload.files_merged",
                "total_ms.$": "$.Payload.total_ms",
            },
        )

        # 5. Cleanup
        cleanup = tasks.LambdaInvoke(
            self, "Cleanup",
            lambda_function=self.snapshot_fn,
            payload=sfn.TaskInput.from_object({
                "action": "cleanup",
                "volume_uuid.$": "$.snapshot.volume_uuid",
                "volume_name.$": "$.volume_name",
                "retain_count.$": "$.retain_count",
                "ontap_mgmt_ip.$": "$.ontap_mgmt_ip",
                # JSONPath references below pull values from state input.
                "ontap_secret_id.$": "$.ontap_secret_id",  # nosec B105
                "ontap_user.$": "$.ontap_user",
            }),
            result_path="$.cleanup",
            result_selector={
                "deleted_count.$": "$.Payload.deleted_count",
                "deleted_snapshots.$": "$.Payload.deleted_snapshots",
            },
        )

        succeed = sfn.Succeed(self, "Succeed")
        scan_failed = sfn.Fail(
            self, "ScanFailed",
            error="ScanError",
            cause="Scan failed; cleanup still ran",
        )

        # If Coordinate/Map/Commit fails, still run Cleanup before failing.
        for step in (coordinate, map_state, commit):
            step.add_catch(cleanup, errors=["States.ALL"], result_path="$.scan_error")

        check_scan = (sfn.Choice(self, "CheckScan")
                      .when(sfn.Condition.is_present("$.scan_error"), scan_failed)
                      .otherwise(succeed))

        definition = (create_snap
                      .next(coordinate)
                      .next(map_state)
                      .next(commit)
                      .next(cleanup)
                      .next(check_scan))

        # Dedicated log group for the state machine. cdk_nag rule
        # AwsSolutions-SF1 expects the state machine to log every event
        # so reviewers can audit each scan invocation end-to-end.
        sfn_log_group = self._log_group(
            "ScanStateMachineLogGroup",
            "fsx-ontap-catalog-scan-state-machine",
        )

        self.state_machine = sfn.StateMachine(
            self, "ScanStateMachine",
            state_machine_name="fsx-ontap-catalog-scan",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            timeout=Duration.minutes(60),
            logs=sfn.LogOptions(
                destination=sfn_log_group,
                level=sfn.LogLevel.ALL,
                include_execution_data=True,
            ),
            # AwsSolutions-SF2: emit traces for every execution so failures
            # can be diagnosed across the snapshot/coordinator/worker/committer
            # Lambda chain.
            tracing_enabled=True,
        )

        # =============================================================
        # Section 6: Shared failure alarm
        # One alarm across all volumes. Dashboards / execution history
        # identify which volume failed.
        # =============================================================
        cw.Alarm(
            self, "ScanFailureAlarm",
            alarm_name="fsx-ontap-catalog-scan-failure",
            alarm_description="metadata catalog scan state machine failures across all volumes",
            metric=self.state_machine.metric_failed(
                period=Duration.minutes(5),
                statistic="Sum",
            ),
            threshold=0,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        )

        # =============================================================
        # Section 7: Per-volume EventBridge rules
        # One rule per volume invokes the shared state machine with
        # the volume's payload. This is the only per-volume
        # CloudFormation resource — O(1) resource growth per volume.
        # =============================================================
        for vol in volumes:
            vol_name = vol["name"]
            vol_safe = vol_name.replace("_", "-")
            s3ap_alias = vol["s3ap_alias"]
            svm_id = vol.get("svm_id", "")
            svm_name = vol.get("svm_name", "")
            max_workers = vol.get("max_workers", 16)
            schedule_expr = vol.get("schedule", "rate(1 hour)")
            retain_count = vol.get("retain_snapshots", default_retain)
            ontap_mgmt_ip = vol["ontap_mgmt_ip"]
            ontap_secret_id = vol["ontap_secret_id"]
            ontap_user = vol["ontap_user"]

            rule = events.Rule(
                self, f"Schedule-{vol_safe}",
                rule_name=f"fsx-ontap-catalog-{vol_name}-schedule",
                description=f"Metadata catalog scan for {vol_name}",
                schedule=events.Schedule.expression(schedule_expr),
            )
            rule.add_target(targets.SfnStateMachine(
                self.state_machine,
                input=events.RuleTargetInput.from_object({
                    "volume_name": vol_name,
                    "s3ap_alias": s3ap_alias,
                    "svm_id": svm_id,
                    "svm_name": svm_name,
                    "max_workers": max_workers,
                    "retain_count": retain_count,
                    "ontap_mgmt_ip": ontap_mgmt_ip,
                    "ontap_secret_id": ontap_secret_id,
                    "ontap_user": ontap_user,
                }),
            ))

        # =============================================================
        # Section 8: cdk_nag suppressions
        # Documented justifications for AwsSolutionsChecks rules that
        # don't apply to this sample. The published code never hard-
        # depends on cdk_nag — these calls no-op when it isn't loaded.
        # =============================================================
        self._apply_cdk_nag_suppressions()

    # ----------------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------------

    def _apply_cdk_nag_suppressions(self):
        """Document why specific AwsSolutionsChecks findings don't apply.

        The cdk_nag aspect (see ``cdk/scanner_synth.py``) is run as part
        of the PCSR review process. The suppressions below capture the
        reasoning for each rule we waive; reviewers can audit them in
        place rather than chasing every false positive.
        """
        if NagSuppressions is None:
            return

        # IAM4 — AWS-managed Lambda execution policies are the standard,
        # least-privilege CloudWatch Logs / VPC ENI permissions. Replacing
        # them would only restate the same permissions verbatim.
        # IAM5 — wildcards inside this stack come from two sources:
        #   1. CDK's automatic grant() helpers (e.g. grant_read_write on
        #      the staging bucket expands to s3:Abort*, s3:GetObject*,
        #      s3:PutObject*, s3:DeleteObject*, s3:List* on bucket/*).
        #   2. Resources whose names aren't known at synth time — S3
        #      Access Point ARNs (per-volume aliases set by the customer
        #      via fsx:CreateAndAttachS3AccessPoint after deploy) and the
        #      Iceberg child tables under the S3 Tables bucket.
        # Both are constrained to this account/region and to specific
        # bucket/table parents, so the effective blast radius is narrow.
        NagSuppressions.add_stack_suppressions(
            self,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "Lambda roles use the AWS-managed AWSLambdaBasicExecutionRole "
                        "(CloudWatch Logs writes) and AWSLambdaVPCAccessExecutionRole "
                        "(ENI lifecycle for the VPC-attached snapshot Lambda). Both are "
                        "the recommended baseline policies for Lambda execution and a "
                        "custom replacement would only restate the same actions."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Wildcards are bounded to this account/region and to specific "
                        "parent ARNs: CDK's grant_read_write expansions on the "
                        "ephemeral staging bucket; the s3:ListBucket/GetObject grant on "
                        "S3 Access Points whose aliases are created by the customer "
                        "post-deploy via fsx:CreateAndAttachS3AccessPoint and therefore "
                        "are not enumerable at synth time; and the s3tables read+commit "
                        "grant on the catalog table bucket and its child tables. The "
                        "committer's s3tables policy is already scoped to "
                        "GetTableBucket/GetNamespace/GetTable/GetTableMetadataLocation/"
                        "UpdateTableMetadataLocation/GetTableData/PutTableData, so "
                        "destructive admin actions (DeleteTable, DeleteTableBucket, "
                        "DeleteNamespace) are excluded."
                    ),
                },
                {
                    "id": "AwsSolutions-L1",
                    "reason": (
                        "Lambda runtime is pinned to PYTHON_3_12 deliberately. The "
                        "sample's Lambda packages are built against that runtime "
                        "(scripts/build_lambdas.sh uses --python-version 3.12 with "
                        "manylinux2014_x86_64 wheels), and we want a stable LTS-aligned "
                        "runtime for sample code rather than auto-tracking the latest "
                        "release. Operators who deploy this sample can bump the runtime "
                        "deliberately and rerun the build script."
                    ),
                },
                {
                    "id": "AwsSolutions-S1",
                    "reason": (
                        "The staging bucket is an ephemeral worker-to-committer Parquet "
                        "handoff. Each scan writes its files and the committer deletes "
                        "them within minutes; a 7-day lifecycle rule cleans up any "
                        "stragglers. There is no customer data and no security signal "
                        "in object access patterns that would justify the operational "
                        "overhead of a server-access-logs bucket. Operators deploying to "
                        "production environments can enable access logging via cdk."
                    ),
                },
            ],
        )

    # ----------------------------------------------------------------

    def _log_group(self, construct_id: str, function_name: str):
        """Create an explicit log group for a Lambda with DESTROY policy.

        Prevents orphaned log groups on stack teardown (and the
        `AlreadyExists` errors that block subsequent redeploys). The
        retention period comes from the catalog config's
        ``log_retention_days`` setting (default 30 days).
        """
        retention = _LOG_RETENTION_LOOKUP.get(
            self._log_retention_days, logs.RetentionDays.ONE_MONTH,
        )
        return logs.LogGroup(
            self, construct_id,
            log_group_name=f"/aws/lambda/{function_name}",
            retention=retention,
            removal_policy=RemovalPolicy.DESTROY,
        )
