"""Unit tests for the consolidated FSx ONTAP metadata catalog CDK stack.

Synths the stack via `cdk.App` + `aws_cdk.assertions` and asserts
resource-level properties. Does not hit AWS — config values are
hand-crafted so the resolver isn't invoked.

Run with: `pytest tests/unit/` from the cdk/ directory.
"""
import pytest
import aws_cdk as cdk
from aws_cdk import assertions

from cdk.catalog_stack import CatalogStack


CATALOG_CONFIG = {
    "name": "fsx-ontap-metadata-catalog",
    "region": "us-east-1",
    "retain_snapshots": 7,
    "ontap_secret_id": "test/fsxadmin",
    "ontap_user": "fsxadmin",
    "vpc_subnet_id": "subnet-0abc1234",
    "vpc_security_group_id": "sg-0def5678",
    "vpc_id": "vpc-0abcdef1234567890",
    "availability_zone": "us-east-1a",
}

VOLUMES = [
    {
        "volume_id": "fsvol-0a1b2c3d4e5f",
        "name": "test_volume",
        "svm_id": "svm-0abc1234",
        "svm_name": "test_svm",
        "fsx_file_system_id": "fs-0abc1234def567890",
        "s3ap_alias": "test-ap-alias-xyz",
        "ontap_mgmt_ip": "10.0.0.1",
        "ontap_secret_id": "test/fsxadmin",
        "ontap_user": "fsxadmin",
        "schedule": "rate(1 hour)",
    },
    {
        "volume_id": "fsvol-1111222233334444",
        "name": "second_volume",
        "svm_id": "svm-0abc1234",
        "svm_name": "test_svm",
        "fsx_file_system_id": "fs-0abc1234def567890",
        "s3ap_alias": "second-ap-alias-xyz",
        "ontap_mgmt_ip": "10.0.0.1",
        "ontap_secret_id": "test/fsxadmin",
        "ontap_user": "fsxadmin",
        "schedule": "rate(4 hours)",
        "max_workers": 32,
    },
    {
        # Volume from a DIFFERENT FSx file system + DIFFERENT secret
        # — exercises the multi-FS / multi-SVM code path.
        "volume_id": "fsvol-aaaabbbbccccdddd0",
        "name": "third_volume_other_fs",
        "svm_id": "svm-9876543210abcdef",
        "svm_name": "other_svm",
        "fsx_file_system_id": "fs-9876543210abcdef0",
        "s3ap_alias": "third-ap-alias-xyz",
        "ontap_mgmt_ip": "10.0.99.1",
        "ontap_secret_id": "fs2/fsxadmin",
        "ontap_user": "fsxadmin",
        "schedule": "rate(1 hour)",
    },
]


@pytest.fixture(scope="module")
def template():
    """Synth the consolidated stack once per test module."""
    app = cdk.App()
    stack = CatalogStack(
        app, "TestStack",
        catalog_config=CATALOG_CONFIG,
        volumes=VOLUMES,
    )
    return assertions.Template.from_stack(stack)


# ------------------------------------------------------------------
# S3 Tables + Iceberg
# ------------------------------------------------------------------

def test_creates_table_bucket_namespace_table(template):
    template.resource_count_is("AWS::S3Tables::TableBucket", 1)
    template.resource_count_is("AWS::S3Tables::Namespace", 1)
    template.resource_count_is("AWS::S3Tables::Table", 1)
    template.has_resource_properties("AWS::S3Tables::TableBucket", {
        "TableBucketName": "fsx-ontap-metadata-catalog",
    })
    template.has_resource_properties("AWS::S3Tables::Namespace", {
        "Namespace": "catalog",
    })
    template.has_resource_properties("AWS::S3Tables::Table", {
        "TableName": "files",
        "OpenTableFormat": "ICEBERG",
    })


def test_iceberg_schema_has_required_columns(template):
    template.has_resource_properties("AWS::S3Tables::Table", {
        "IcebergMetadata": assertions.Match.object_like({
            "IcebergSchema": assertions.Match.object_like({
                "SchemaFieldList": assertions.Match.array_with([
                    assertions.Match.object_like({
                        "Name": "volume_name", "Type": "string", "Required": True,
                    }),
                    assertions.Match.object_like({
                        "Name": "dt", "Type": "date", "Required": True,
                    }),
                    assertions.Match.object_like({
                        "Name": "path", "Type": "string", "Required": True,
                    }),
                    assertions.Match.object_like({
                        "Name": "size_bytes", "Type": "long",
                    }),
                    assertions.Match.object_like({
                        "Name": "mtime", "Type": "timestamp",
                    }),
                ])
            })
        })
    })


# ------------------------------------------------------------------
# Lambda functions
# ------------------------------------------------------------------

def test_has_expected_lambdas(template):
    """5 FSx ONTAP catalog Lambdas + athena-setup Provider framework handler +
    S3 auto-delete-objects custom resource handler = 7 Lambda functions."""
    template.resource_count_is("AWS::Lambda::Function", 7)
    functions = template.find_resources("AWS::Lambda::Function")
    names = {v["Properties"].get("FunctionName")
             for v in functions.values()
             if "FunctionName" in v["Properties"]}
    for expected in [
        "fsx-ontap-catalog-snapshot", "fsx-ontap-catalog-coordinator",
        "fsx-ontap-catalog-worker", "fsx-ontap-catalog-committer", "fsx-ontap-catalog-athena-setup",
    ]:
        assert expected in names, f"Expected Lambda {expected!r} not found"


def test_catalog_lambdas_use_python_3_12(template):
    resources = template.find_resources("AWS::Lambda::Function")
    catalog_fns = [
        v for v in resources.values()
        if v["Properties"].get("FunctionName", "").startswith("fsx-ontap-catalog-")
    ]
    assert len(catalog_fns) == 5, f"Expected 5 fsx-ontap-catalog-* Lambdas, got {len(catalog_fns)}"
    runtimes = {v["Properties"]["Runtime"] for v in catalog_fns}
    assert runtimes == {"python3.12"}, f"Non-python3.12 runtimes: {runtimes}"


def test_snapshot_lambda_is_vpc_attached(template):
    template.has_resource_properties("AWS::Lambda::Function", {
        "FunctionName": "fsx-ontap-catalog-snapshot",
        "VpcConfig": assertions.Match.object_like({
            "SubnetIds": assertions.Match.any_value(),
            "SecurityGroupIds": assertions.Match.any_value(),
        })
    })


def test_snapshot_lambda_has_no_ontap_env_vars(template):
    """ONTAP context is now per-invocation (event payload), not env vars."""
    resources = template.find_resources("AWS::Lambda::Function")
    snap = next(
        v for v in resources.values()
        if v["Properties"].get("FunctionName") == "fsx-ontap-catalog-snapshot"
    )
    env_vars = (snap["Properties"].get("Environment") or {}).get("Variables") or {}
    for forbidden in ("ONTAP_MGMT_IP", "ONTAP_SECRET_ID", "ONTAP_USER"):
        assert forbidden not in env_vars, (
            f"Snapshot Lambda should not have {forbidden} in env vars; "
            "it should be supplied per-invocation via the event payload."
        )


def test_snapshot_lambda_iam_grants_all_volume_secrets(template):
    """The snapshot role must grant secretsmanager:GetSecretValue on the
    union of all configured per-volume ontap_secret_ids."""
    # In this fixture, two distinct secret IDs appear across volumes:
    #   "test/fsxadmin" (volumes 1 & 2) and "fs2/fsxadmin" (volume 3).
    # Both must appear in the role's policy.
    policies = template.find_resources("AWS::IAM::Policy")
    snapshot_policies = [
        p for p in policies.values()
        if any(role for role in p["Properties"].get("Roles", [])
               if "SnapshotRole" in str(role))
    ]
    assert len(snapshot_policies) >= 1, "Expected a SnapshotRole policy"

    statements = snapshot_policies[0]["Properties"]["PolicyDocument"]["Statement"]
    secrets_statements = [
        s for s in statements
        if "secretsmanager:GetSecretValue" in (s.get("Action") if isinstance(s.get("Action"), list)
                                               else [s.get("Action")])
    ]
    assert len(secrets_statements) >= 1, "Expected secretsmanager:GetSecretValue statement"

    # Resources is either a string or list; normalize
    resources = secrets_statements[0]["Resource"]
    resources_str = str(resources)
    assert "test/fsxadmin" in resources_str, (
        "Expected per-volume secret 'test/fsxadmin' in role's resource list"
    )
    assert "fs2/fsxadmin" in resources_str, (
        "Expected per-volume override secret 'fs2/fsxadmin' in role's resource list"
    )


def test_worker_has_staging_bucket_env(template):
    template.has_resource_properties("AWS::Lambda::Function", {
        "FunctionName": "fsx-ontap-catalog-worker",
        "Environment": assertions.Match.object_like({
            "Variables": assertions.Match.object_like({
                "STAGING_BUCKET": assertions.Match.any_value(),
            })
        })
    })


def test_committer_has_table_and_staging_env(template):
    template.has_resource_properties("AWS::Lambda::Function", {
        "FunctionName": "fsx-ontap-catalog-committer",
        "Environment": assertions.Match.object_like({
            "Variables": assertions.Match.object_like({
                "TABLE_BUCKET_ARN": assertions.Match.any_value(),
                "STAGING_BUCKET": assertions.Match.any_value(),
                "NAMESPACE": "catalog",
                "TABLE_NAME": "files",
            })
        })
    })


# ------------------------------------------------------------------
# Staging bucket + Athena
# ------------------------------------------------------------------

def test_has_staging_bucket_with_lifecycle(template):
    template.has_resource_properties("AWS::S3::Bucket", {
        "LifecycleConfiguration": assertions.Match.object_like({
            "Rules": assertions.Match.array_with([
                assertions.Match.object_like({"ExpirationInDays": 7})
            ])
        })
    })


def test_has_athena_setup_custom_resource(template):
    resources = template.find_resources("AWS::CloudFormation::CustomResource")
    assert len(resources) >= 1, "Expected at least one CustomResource (AthenaSetup)"
    template.has_resource_properties("AWS::IAM::Policy", {
        "PolicyDocument": assertions.Match.object_like({
            "Statement": assertions.Match.array_with([
                assertions.Match.object_like({
                    "Action": assertions.Match.array_with([
                        "glue:GetCatalog",
                        "glue:CreateCatalog",
                        "glue:PassConnection",
                    ]),
                })
            ])
        })
    })


# ------------------------------------------------------------------
# State machine (shared, volume-agnostic)
# ------------------------------------------------------------------

def test_single_shared_state_machine(template):
    """Exactly ONE state machine across the whole deployment."""
    template.resource_count_is("AWS::StepFunctions::StateMachine", 1)
    template.has_resource_properties("AWS::StepFunctions::StateMachine", {
        "StateMachineName": "fsx-ontap-catalog-scan",
    })


def test_state_machine_contains_all_5_pipeline_states(template):
    resources = template.find_resources("AWS::StepFunctions::StateMachine")
    assert len(resources) == 1
    sm = list(resources.values())[0]["Properties"]
    raw = str(sm.get("DefinitionString", ""))
    for state in ["CreateSnapshot", "Coordinate", "WorkerMap", "Commit", "Cleanup"]:
        assert state in raw, f"State {state!r} missing from state machine definition"


def test_state_machine_reads_volume_name_from_input(template):
    """Volume name must come from the state machine input, not be baked in."""
    resources = template.find_resources("AWS::StepFunctions::StateMachine")
    sm = list(resources.values())[0]["Properties"]
    raw = str(sm.get("DefinitionString", ""))
    assert "$.volume_name" in raw, \
        "State machine should read volume_name from input ($.volume_name)"


def test_state_machine_logs_all_events_with_execution_data(template):
    """cdk_nag AwsSolutions-SF1: state machine must log every event end-to-end.

    Locked in via PCSR review (V2214818842): a dedicated CloudWatch log group
    receives Level=ALL with IncludeExecutionData=True so every scan invocation
    is auditable from CreateSnapshot through Cleanup.
    """
    resources = template.find_resources("AWS::StepFunctions::StateMachine")
    sm = list(resources.values())[0]["Properties"]
    log_cfg = sm.get("LoggingConfiguration") or {}
    assert log_cfg.get("Level") == "ALL", \
        f"State machine LoggingConfiguration.Level must be ALL, got {log_cfg.get('Level')!r}"
    assert log_cfg.get("IncludeExecutionData") is True, \
        "State machine must log execution data (IncludeExecutionData=True)"
    destinations = log_cfg.get("Destinations") or []
    assert destinations, "State machine must have a log-group destination"


def test_state_machine_xray_tracing_enabled(template):
    """cdk_nag AwsSolutions-SF2: X-Ray tracing on the state machine."""
    resources = template.find_resources("AWS::StepFunctions::StateMachine")
    sm = list(resources.values())[0]["Properties"]
    trace_cfg = sm.get("TracingConfiguration") or {}
    assert trace_cfg.get("Enabled") is True, \
        "State machine must have TracingConfiguration.Enabled=True"


def test_state_machine_has_dedicated_log_group(template):
    """The state machine emits to a CDK-managed log group named for the scan workflow."""
    log_groups = template.find_resources("AWS::Logs::LogGroup")
    sm_log_groups = [
        v for v in log_groups.values()
        if "scan-state-machine" in str(v.get("Properties", {}).get("LogGroupName", ""))
    ]
    assert len(sm_log_groups) == 1, \
        f"Expected exactly 1 state-machine log group, got {len(sm_log_groups)}"


# ------------------------------------------------------------------
# cdk_nag-driven hardening
# ------------------------------------------------------------------

def test_staging_bucket_enforces_ssl(template):
    """cdk_nag AwsSolutions-S10: staging bucket policy denies non-TLS requests."""
    policies = template.find_resources("AWS::S3::BucketPolicy")
    staging_policies = [
        v for k, v in policies.items() if "StagingBucket" in k
    ]
    assert staging_policies, "Expected a BucketPolicy on the staging bucket"
    statements = staging_policies[0]["Properties"]["PolicyDocument"]["Statement"]
    deny_non_tls = [
        s for s in statements
        if s.get("Effect") == "Deny"
        and "aws:SecureTransport" in str(s.get("Condition", {}))
    ]
    assert deny_non_tls, \
        "Staging bucket policy must Deny requests where aws:SecureTransport=false"


# ------------------------------------------------------------------
# Per-volume EventBridge rules
# ------------------------------------------------------------------

def test_one_eventbridge_rule_per_volume(template):
    """One EventBridge rule per volume in config."""
    template.resource_count_is("AWS::Events::Rule", len(VOLUMES))


def test_eventbridge_rule_names_match_volumes(template):
    resources = template.find_resources("AWS::Events::Rule")
    names = {v["Properties"].get("Name") for v in resources.values()}
    for vol in VOLUMES:
        expected = f"fsx-ontap-catalog-{vol['name']}-schedule"
        assert expected in names, f"Expected EventBridge rule {expected!r}"


def test_eventbridge_rule_uses_per_volume_schedule(template):
    resources = template.find_resources("AWS::Events::Rule")
    schedules = {v["Properties"].get("Name"): v["Properties"].get("ScheduleExpression")
                 for v in resources.values()}
    assert schedules["fsx-ontap-catalog-test_volume-schedule"] == "rate(1 hour)"
    assert schedules["fsx-ontap-catalog-second_volume-schedule"] == "rate(4 hours)"


def test_eventbridge_target_input_contains_volume_payload(template):
    """Each rule's target input must carry the volume's payload
    (volume identity + scan parameters + ONTAP context)."""
    resources = template.find_resources("AWS::Events::Rule")
    for v in resources.values():
        targets = v["Properties"]["Targets"]
        input_str = targets[0]["Input"]
        # Volume identity + scan parameters
        assert "volume_name" in input_str
        assert "s3ap_alias" in input_str
        assert "svm_id" in input_str
        assert "max_workers" in input_str
        assert "retain_count" in input_str
        # ONTAP context flows per-invocation so a single deployment can
        # serve volumes from multiple file systems / SVMs / credentials.
        assert "ontap_mgmt_ip" in input_str
        assert "ontap_secret_id" in input_str
        assert "ontap_user" in input_str
        # volume_uuid must NOT be baked into the input — it's resolved
        # at runtime by the snapshot Lambda.
        assert "volume_uuid" not in input_str


def test_eventbridge_input_carries_per_volume_ontap_overrides(template):
    """When a volume specifies a different ontap_secret_id, that
    override must flow into its EventBridge rule's input — not the
    catalog-level default."""
    resources = template.find_resources("AWS::Events::Rule")
    rules_by_name = {v["Properties"].get("Name"): v["Properties"] for v in resources.values()}

    third = rules_by_name["fsx-ontap-catalog-third_volume_other_fs-schedule"]
    input_str = third["Targets"][0]["Input"]
    assert "fs2/fsxadmin" in input_str, (
        "Volume's ontap_secret_id override should appear in its rule's input"
    )
    assert "10.0.99.1" in input_str, (
        "Volume's ontap_mgmt_ip (derived from its own FSx file system) "
        "should appear in its rule's input"
    )


# ------------------------------------------------------------------
# Failure alarm (shared across all volumes)
# ------------------------------------------------------------------

def test_single_shared_failure_alarm(template):
    """One shared alarm covers all volumes. No per-volume alarms."""
    template.resource_count_is("AWS::CloudWatch::Alarm", 1)
    template.has_resource_properties("AWS::CloudWatch::Alarm", {
        "AlarmName": "fsx-ontap-catalog-scan-failure",
        "MetricName": "ExecutionsFailed",
        "Namespace": "AWS/States",
        "ComparisonOperator": "GreaterThanThreshold",
        "Threshold": 0,
    })
