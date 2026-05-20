"""Resolver — turns a small FSx ONTAP metadata catalog config into the fully-specified
form the stacks need, by calling AWS APIs at CDK synth time.

Input config shape (minimal):
    catalog:
      region: us-east-1
      vpc_subnet_id: subnet-xxx
      vpc_security_group_id: sg-xxx
      retain_snapshots: 7
      # Catalog-level defaults (used when a volume doesn't override):
      ontap_secret_id: ...
      ontap_user: fsxadmin

    volumes:
      - volume_id: fsvol-xxxxxxx
        schedule: "rate(1 hour)"
        max_workers: 16              # optional
        ontap_secret_id: ...         # optional override
        ontap_user: ...              # optional override

After resolve(config), each volume gains:
    name:               <from describe-volumes>
    svm_id:             <from describe-volumes>
    fsx_file_system_id: <from describe-volumes>
    ontap_mgmt_ip:      <from describe-file-systems for that volume's FSx>
    s3ap_alias:         <from describe-s3-access-point-attachments>
    ontap_secret_id:    <volume override OR catalog default>
    ontap_user:         <volume override OR catalog default OR "fsxadmin">

Per-volume `ontap_mgmt_ip`, `ontap_secret_id`, `ontap_user`, and
`svm_id` flow into the EventBridge rule's target input so that one
deployment can serve volumes across multiple FSx file systems and SVMs
that have different credentials and management endpoints.

If a field is already present in the config (hand-specified), it's
left alone — enables backward-compatibility during refactors.
"""
from __future__ import annotations

import logging

import boto3

logger = logging.getLogger(__name__)


def _resolve_mgmt_ip(fsx, file_system_id: str) -> str:
    """Get the ONTAP cluster-management endpoint IP from a file system ID."""
    r = fsx.describe_file_systems(FileSystemIds=[file_system_id])
    fs = r["FileSystems"][0]
    mgmt = fs["OntapConfiguration"]["Endpoints"]["Management"]
    ips = mgmt.get("IpAddresses") or []
    if ips:
        return ips[0]
    return mgmt["DNSName"]


def _resolve_volume(fsx, volume_id: str) -> dict:
    """Get ONTAP volume name, SVM ID, and parent file system ID."""
    r = fsx.describe_volumes(VolumeIds=[volume_id])
    v = r["Volumes"][0]
    oc = v["OntapConfiguration"]
    return {
        "name": v["Name"],
        "svm_id": oc["StorageVirtualMachineId"],
        "fsx_file_system_id": v["FileSystemId"],
        "junction_path": oc.get("JunctionPath"),
    }


def _resolve_s3ap_alias(fsx, volume_id: str) -> str:
    """Get the S3AP alias attached to a volume."""
    r = fsx.describe_s3_access_point_attachments(
        Filters=[{"Name": "volume-id", "Values": [volume_id]}]
    )
    attachments = r.get("S3AccessPointAttachments") or []
    if not attachments:
        raise ValueError(
            f"No S3 Access Point attached to volume {volume_id}. "
            f"Attach one with `aws fsx create-and-attach-s3-access-point` first."
        )
    return attachments[0]["S3AccessPoint"]["Alias"]


def _resolve_svm_name(fsx, svm_id: str) -> str:
    """Get the ONTAP SVM name from FSx's StorageVirtualMachineId.

    The snapshot Lambda uses ONTAP REST, which filters volumes by
    ``svm.name`` (or by an actual ONTAP SVM UUID — *not* by FSx's
    ``svm-XXXX`` resource handle). We look up the name once at synth
    time so the runtime query is a simple name match.
    """
    r = fsx.describe_storage_virtual_machines(StorageVirtualMachineIds=[svm_id])
    return r["StorageVirtualMachines"][0]["Name"]


def resolve(config: dict) -> dict:
    """Resolve all derivable per-volume fields by calling AWS APIs.

    Each volume independently resolves its own FSx file system,
    management endpoint, SVM, and S3AP. Secrets and ONTAP user
    fall back from per-volume → catalog default → "fsxadmin".

    The catalog-level VPC ID and availability zone are derived from
    the configured subnet so the customer doesn't have to specify
    them separately.
    """
    cat = config["catalog"]
    region = cat.get("region", "us-east-1")
    fsx = boto3.client("fsx", region_name=region)
    ec2 = boto3.client("ec2", region_name=region)

    # Derive VPC ID and AZ from the configured subnet so they don't
    # need to be carried separately in the config.
    if "vpc_id" not in cat or "availability_zone" not in cat:
        subnet_id = cat["vpc_subnet_id"]
        r = ec2.describe_subnets(SubnetIds=[subnet_id])
        subnet = r["Subnets"][0]
        cat.setdefault("vpc_id", subnet["VpcId"])
        cat.setdefault("availability_zone", subnet["AvailabilityZone"])
        logger.info(
            "Resolved subnet %s: vpc=%s az=%s",
            subnet_id, cat["vpc_id"], cat["availability_zone"],
        )

    # Catalog-level defaults for ONTAP credentials
    default_secret = cat.get("ontap_secret_id")
    default_user = cat.get("ontap_user", "fsxadmin")

    # Caches so we don't re-call describe-* once per volume on shared
    # file systems / SVMs.
    mgmt_ip_cache: dict = {}
    svm_name_cache: dict = {}

    for vol in config.get("volumes", []):
        vid = vol["volume_id"]

        # 1. Derive name, svm_id, fsx_file_system_id from the volume itself
        if any(k not in vol for k in ("name", "svm_id", "fsx_file_system_id")):
            info = _resolve_volume(fsx, vid)
            vol.setdefault("name", info["name"])
            vol.setdefault("svm_id", info["svm_id"])
            vol.setdefault("fsx_file_system_id", info["fsx_file_system_id"])

        # 2. Derive ontap_mgmt_ip from the volume's FSx file system
        if "ontap_mgmt_ip" not in vol:
            fs_id = vol["fsx_file_system_id"]
            if fs_id not in mgmt_ip_cache:
                mgmt_ip_cache[fs_id] = _resolve_mgmt_ip(fsx, fs_id)
            vol["ontap_mgmt_ip"] = mgmt_ip_cache[fs_id]

        # 3. Derive ONTAP-side SVM name (ONTAP REST filters by svm.name,
        #    not by FSx's StorageVirtualMachineId).
        if "svm_name" not in vol:
            svm_id = vol["svm_id"]
            if svm_id not in svm_name_cache:
                svm_name_cache[svm_id] = _resolve_svm_name(fsx, svm_id)
            vol["svm_name"] = svm_name_cache[svm_id]

        # 4. Derive S3 Access Point alias
        if "s3ap_alias" not in vol:
            vol["s3ap_alias"] = _resolve_s3ap_alias(fsx, vid)

        # 5. Resolve ONTAP credentials per-volume → catalog default
        if "ontap_secret_id" not in vol:
            if not default_secret:
                raise ValueError(
                    f"Volume {vid} ({vol['name']}) has no ontap_secret_id and "
                    "no catalog-level default is set. Either set "
                    "catalog.ontap_secret_id or supply an override on the volume."
                )
            vol["ontap_secret_id"] = default_secret
        vol.setdefault("ontap_user", default_user)

        logger.info(
            "Resolved volume %s: name=%s fs=%s svm=%s svm_name=%s alias=%s mgmt=%s",
            vid, vol["name"], vol["fsx_file_system_id"], vol["svm_id"],
            vol["svm_name"], vol["s3ap_alias"], vol["ontap_mgmt_ip"],
        )
        # ontap_secret_id and ontap_user are deliberately omitted from
        # this log line. The secret identifier (a Secrets Manager
        # name/ARN — not the password itself) and the admin username
        # are sensitive enough that we don't emit them at synth time.
        # The IAM policy and the EventBridge rule's target input still
        # carry them where they're actually needed.

    return config
