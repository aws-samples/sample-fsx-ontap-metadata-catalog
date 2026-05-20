"""FSx ONTAP catalog Athena-integration setup Lambda.

CloudFormation CustomResource that ensures the account has an
`s3tablescatalog` federated catalog in Glue, configured with
IAM_ALLOWED_PRINCIPALS default permissions so Athena can query S3
Tables without Lake Formation grants.

On Create/Update:
  - Check if `s3tablescatalog` exists
  - If missing: create it
  - If exists: inspect its default permissions
      - Already IAM_ALLOWED_PRINCIPALS → no-op (good)
      - Otherwise → leave it alone and log a warning (do NOT silently
        replace a catalog that other workloads may depend on)

On Delete:
  - No-op. The federated catalog is account-scoped and may be used by
    other S3 Tables workloads, so this stack never deletes it. Even if
    we created it on first deploy, we leave it intact on teardown. A
    stable PhysicalResourceId (set by `send_cfn_response`) makes
    Update/Delete a single logical resource so CloudFormation never
    issues a stray Delete from a logical-id rotation.

Event shape (standard CustomResource):
  RequestType: Create | Update | Delete
  ResourceProperties.Region: us-east-1
  ResourceProperties.AccountId: 123456789012
"""
import json
import logging
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def send_cfn_response(event, status, data=None, reason=""):
    body = json.dumps({
        "Status": status,
        "Reason": reason or "See CloudWatch Logs",
        "PhysicalResourceId": event.get("PhysicalResourceId",
                                        "fsx-ontap-catalog-athena-integration"),
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "NoEcho": False,
        "Data": data or {},
    })
    req = urllib.request.Request(event["ResponseURL"], data=body.encode(),
                                 method="PUT",
                                 headers={"Content-Type": ""})
    # ResponseURL is a CloudFormation-issued pre-signed S3 URL passed
    # via the custom-resource event; not user-controlled input.
    with urllib.request.urlopen(req) as resp:  # nosec B310
        logger.info("CFN response: %s", resp.status)


def ensure_federated_catalog(region, account_id):
    """Check / create the s3tablescatalog federated catalog."""
    glue = boto3.client("glue", region_name=region)

    try:
        existing = glue.get_catalog(CatalogId="s3tablescatalog")
        cat = existing["Catalog"]
        logger.info("Existing s3tablescatalog found: %s", cat.get("ResourceArn"))

        # Check if default permissions include IAM_ALLOWED_PRINCIPALS
        default_perms = (cat.get("CreateDatabaseDefaultPermissions") or []) + \
                        (cat.get("CreateTableDefaultPermissions") or [])
        has_iam_open = any(
            (p.get("Principal") or {}).get("DataLakePrincipalIdentifier") == "IAM_ALLOWED_PRINCIPALS"
            for p in default_perms
        )
        if has_iam_open:
            logger.info("Existing catalog already uses IAM_ALLOWED_PRINCIPALS — leaving alone")
            return {"State": "AlreadyIamOpen", "CatalogArn": cat.get("ResourceArn")}
        else:
            logger.warning(
                "Existing s3tablescatalog is NOT configured with IAM_ALLOWED_PRINCIPALS. "
                "Leaving it alone; Athena queries may fail until Lake Formation grants "
                "are set or the catalog is recreated manually. See "
                "https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-tables-integrating-aws.html"
            )
            return {"State": "ExistingLakeFormationGated", "CatalogArn": cat.get("ResourceArn")}

    except glue.exceptions.EntityNotFoundException:
        logger.info("s3tablescatalog does not exist — creating with IAM_ALLOWED_PRINCIPALS")
        catalog_input = {
            "Name": "s3tablescatalog",
            "CatalogInput": {
                "FederatedCatalog": {
                    "Identifier": f"arn:aws:s3tables:{region}:{account_id}:bucket/*",
                    "ConnectionName": "aws:s3tables",
                },
                "CreateDatabaseDefaultPermissions": [{
                    "Principal": {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"},
                    "Permissions": ["ALL"],
                }],
                "CreateTableDefaultPermissions": [{
                    "Principal": {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"},
                    "Permissions": ["ALL"],
                }],
                "AllowFullTableExternalDataAccess": "True",
            },
        }
        glue.create_catalog(**catalog_input)
        logger.info("Created s3tablescatalog federated catalog")
        return {"State": "Created", "CatalogArn": f"arn:aws:glue:{region}:{account_id}:catalog/s3tablescatalog"}


def delete_federated_catalog_noop(event):
    """No-op Delete handler.

    The Glue federated `s3tablescatalog` is an account-scoped resource
    that other S3 Tables workloads in the same account may depend on,
    so this stack never deletes it. We previously tried to delete the
    catalog only when this stack created it, identifying that case
    via the PhysicalResourceId. That approach is unsafe: any change
    to the PhysicalResourceId between Create and Update (e.g., the
    handler returning a different state on a re-invocation) would
    cause CloudFormation to issue a stray Delete for the prior ID,
    which would silently remove a catalog that's still in use. Always
    no-op'ing on Delete avoids that whole class of bug.
    """
    physical_id = event.get("PhysicalResourceId", "")
    logger.info(
        "Delete request for %r — leaving the federated catalog in place "
        "(account-scoped, shared with other workloads)", physical_id,
    )
    return {"State": "NoOp"}


def handler(event, context):
    logger.info("event: %s", json.dumps({k: v for k, v in event.items() if k != "ResponseURL"}))
    request_type = event["RequestType"]
    props = event.get("ResourceProperties", {})
    region = props.get("Region") or context.invoked_function_arn.split(":")[3]
    account_id = props.get("AccountId") or context.invoked_function_arn.split(":")[4]

    try:
        if request_type in ("Create", "Update"):
            result = ensure_federated_catalog(region, account_id)
            # PhysicalResourceId is left untouched so it stays at the
            # default ("fsx-ontap-catalog-athena-integration", set in
            # send_cfn_response). A stable ID across Create+Update is
            # what keeps CloudFormation from issuing a stray Delete
            # for an old physical resource on stack updates.
            send_cfn_response(event, "SUCCESS", data=result)
        elif request_type == "Delete":
            result = delete_federated_catalog_noop(event)
            send_cfn_response(event, "SUCCESS", data=result)
        else:
            send_cfn_response(event, "FAILED", reason=f"Unknown RequestType: {request_type}")
    except Exception as e:
        logger.exception("handler failed")
        # On Delete failure, still report SUCCESS so the stack can
        # finish tearing down. Customers can clean up manually.
        if request_type == "Delete":
            logger.warning("Reporting SUCCESS on Delete despite error to "
                           "allow stack teardown. Manual cleanup may be required.")
            send_cfn_response(event, "SUCCESS", data={"State": "DeleteFailed", "Error": str(e)})
        else:
            send_cfn_response(event, "FAILED", reason=str(e))
