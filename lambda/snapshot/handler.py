"""FSx ONTAP catalog snapshot Lambda.

Two operations:
  action=create  → create a new ONTAP snapshot and return its name
  action=cleanup → delete old fsx-ontap-catalog-* snapshots, retaining last N

Event shape (per invocation):
{
  "action":          "create" | "cleanup",
  "volume_uuid":     "d99a3d71-...",      # optional; resolved from name if absent
  "volume_name":     "engineering",        # required for create
  "svm_id":          "svm-...",            # optional FSx SVM ID (for logs)
  "svm_name":        "fsx",                # optional ONTAP SVM name (for filter)
  "retain_count":    7,                    # cleanup only
  "ontap_mgmt_ip":   "198.51.100.10",     # required: ONTAP cluster mgmt endpoint
  "ontap_secret_id": "fsx/fsxadmin/...",   # required: Secrets Manager secret ID for password
  "ontap_user":      "fsxadmin"            # required: ONTAP admin username
}

ONTAP context is read from the event payload (not Lambda env vars) so
that one Lambda function can serve volumes across multiple FSx file
systems and SVMs that have different credentials and management endpoints.
"""
import datetime as dt
import json
import logging
import os
import time
import urllib.request
import urllib.parse
import ssl
import base64

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "us-east-1")

_sm = boto3.client("secretsmanager", region_name=REGION)

# Per-secret password cache. Keyed by secret_id so a single Lambda
# warm container can serve multiple file systems' credentials without
# re-fetching from Secrets Manager on every invocation.
_password_cache: dict = {}

# ONTAP REST uses a self-signed cert on FSx; skip verification.
_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE


def _ontap_password(secret_id: str) -> str:
    """Fetch the ONTAP admin password from AWS Secrets Manager.

    Supports the two common Secrets Manager value shapes:

    1. **JSON object** (the default for FSx-console-managed credentials,
       Secrets Manager rotation lambdas, and most IaC patterns), e.g.
       ``{"username": "fsxadmin", "password": "<your-password>"}``. We
       extract the value of the ``password`` key.
    2. **Plain string** — the entire ``SecretString`` *is* the password.
       Useful for hand-created secrets.

    The result is cached per warm Lambda container so subsequent calls
    in the same execution don't hit Secrets Manager again. Cold starts
    re-fetch, which means rotated passwords are picked up automatically.
    """
    pw = _password_cache.get(secret_id)
    if pw is None:
        secret_string = _sm.get_secret_value(SecretId=secret_id)["SecretString"]
        try:
            parsed = json.loads(secret_string)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "password" in parsed:
            pw = parsed["password"]
        else:
            pw = secret_string
        _password_cache[secret_id] = pw
    return pw


def _ontap_request(ctx: dict, method: str, path: str, body=None):
    """Make an ONTAP REST request using the per-invocation context.

    `ctx` carries:
        mgmt_ip:    ONTAP cluster management endpoint
        secret_id:  Secrets Manager secret holding the password
        user:       ONTAP admin username
    """
    url = f"https://{ctx['mgmt_ip']}{path}"
    auth = base64.b64encode(
        f"{ctx['user']}:{_ontap_password(ctx['secret_id'])}".encode()
    ).decode()
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    # URL is built from validated config (https + ONTAP cluster
    # mgmt endpoint), not user-controlled input.
    with urllib.request.urlopen(req, context=_ssl_ctx, timeout=30) as resp:  # nosec B310
        return json.loads(resp.read().decode() or "{}")


def create_snapshot(ctx: dict, volume_uuid: str, volume_name: str):
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    name = f"fsx-ontap-catalog-{ts}"
    logger.info("creating snapshot %s on volume %s", name, volume_uuid)
    resp = _ontap_request(
        ctx, "POST",
        f"/api/storage/volumes/{volume_uuid}/snapshots?return_records=true",
        body={"name": name},
    )
    logger.info("snapshot create response: %s", resp)

    # Response is a job reference; poll briefly.
    job = resp.get("job")
    if job and "uuid" in job:
        job_uuid = job["uuid"]
        for _ in range(30):
            j = _ontap_request(ctx, "GET", f"/api/cluster/jobs/{job_uuid}")
            state = j.get("state")
            logger.info("job %s state=%s", job_uuid, state)
            if state in ("success", "failure"):
                if state == "failure":
                    raise RuntimeError(f"Snapshot create job failed: {j}")
                break
            time.sleep(1)

    # Confirm and get UUID.
    snaps = _ontap_request(
        ctx, "GET",
        f"/api/storage/volumes/{volume_uuid}/snapshots?name={name}",
    )
    records = snaps.get("records") or []
    if not records:
        raise RuntimeError(f"Snapshot {name} not found after creation")
    return {"snapshot_name": name, "snapshot_uuid": records[0]["uuid"]}


def cleanup_snapshots(ctx: dict, volume_uuid: str, retain_count: int):
    """Delete old fsx-ontap-catalog-* snapshots, keep most recent `retain_count`."""
    snaps = _ontap_request(
        ctx, "GET",
        f"/api/storage/volumes/{volume_uuid}/snapshots"
        f"?fields=name,create_time&name=fsx-ontap-catalog-*"
        f"&order_by=create_time%20desc",
    )
    records = snaps.get("records") or []
    logger.info("found %d fsx-ontap-catalog-* snapshots, retaining %d", len(records), retain_count)
    to_delete = records[retain_count:]
    deleted = []
    for r in to_delete:
        uuid = r["uuid"]
        name = r["name"]
        logger.info("deleting snapshot %s (%s)", name, uuid)
        try:
            _ontap_request(
                ctx, "DELETE",
                f"/api/storage/volumes/{volume_uuid}/snapshots/{uuid}",
            )
            deleted.append(name)
        except Exception as e:
            logger.warning("failed to delete %s: %s", name, e)
    return {"deleted_count": len(deleted), "deleted_snapshots": deleted}


def _resolve_volume_uuid(ctx: dict, volume_name: str, svm_name: str = None) -> str:
    """Look up the ONTAP volume UUID given a volume name.

    When ``svm_name`` is provided, the query is scoped to that SVM —
    multiple volumes can share a name across SVMs in a single ONTAP
    cluster, so the SVM scope is required to disambiguate. The CDK
    resolver derives ``svm_name`` from FSx's
    ``StorageVirtualMachineId`` at synth time and passes it through
    the EventBridge rule and Step Functions state input.
    """
    query = (
        "/api/storage/volumes"
        f"?name={urllib.parse.quote(volume_name)}"
        "&fields=uuid,svm.name"
    )
    if svm_name:
        query += f"&svm.name={urllib.parse.quote(svm_name)}"
    resp = _ontap_request(ctx, "GET", query)
    records = resp.get("records") or []
    if not records:
        raise RuntimeError(
            f"No ONTAP volume named {volume_name}"
            + (f" in SVM {svm_name}" if svm_name else "")
        )
    if len(records) == 1:
        return records[0]["uuid"]
    logger.warning(
        "Multiple ONTAP volumes named %r found; using first. "
        "Pass svm_name to disambiguate.", volume_name,
    )
    return records[0]["uuid"]


def _ontap_ctx(event: dict) -> dict:
    """Extract the ONTAP context fields from the event."""
    missing = [k for k in ("ontap_mgmt_ip", "ontap_secret_id", "ontap_user")
               if not event.get(k)]
    if missing:
        raise ValueError(
            f"Event is missing required ONTAP context fields: {missing}. "
            "These should be supplied by the EventBridge target input."
        )
    return {
        "mgmt_ip": event["ontap_mgmt_ip"],
        "secret_id": event["ontap_secret_id"],
        "user": event["ontap_user"],
    }


def handler(event, context):
    ctx = _ontap_ctx(event)
    action = event.get("action", "create")
    volume_uuid = event.get("volume_uuid")
    volume_name = event.get("volume_name", "unknown")

    if not volume_uuid:
        if not event.get("volume_name"):
            raise ValueError("Either volume_uuid or volume_name required")
        volume_uuid = _resolve_volume_uuid(ctx, volume_name, event.get("svm_name"))
        logger.info("Resolved volume_name=%s → uuid=%s", volume_name, volume_uuid)

    logger.info("action=%s volume=%s uuid=%s mgmt=%s",
                action, volume_name, volume_uuid, ctx["mgmt_ip"])

    if action == "create":
        result = create_snapshot(ctx, volume_uuid, volume_name)
        result["volume_uuid"] = volume_uuid
        return result
    elif action == "cleanup":
        retain = int(event.get("retain_count", 7))
        return cleanup_snapshots(ctx, volume_uuid, retain)
    else:
        raise ValueError(f"Unknown action: {action}")
