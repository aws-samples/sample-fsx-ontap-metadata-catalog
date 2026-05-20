"""FSx ONTAP catalog coordinator Lambda.

Runs once at the start of a scan. Lists top-level directories under
`.snapshot/<name>/` and splits them into N batches of approximately equal
count. Workers then scan in parallel.

Event:
{
  "volume_name": ...,
  "snapshot_name": ...,
  "s3ap_alias": ...,
  "max_workers": 32           # optional, defaults to 32
}

Returns:
{
  "scan_id":   "<vol>_<snap>",
  "scan_date": "2026-05-14",   # ISO date; threaded to workers + committer
  "batches": [
    {"worker_id": "00", "prefixes": ["foo/", "bar/"]},
    {"worker_id": "01", "prefixes": ["baz/"]},
    ...
  ]
}
"""
import datetime as dt
import logging
import os

import boto3
from botocore.config import Config

logger = logging.getLogger()
logger.setLevel(logging.INFO)

USER_AGENT_CONFIG = Config(user_agent_extra="fsx-ontap-catalog/coordinator/1.0")


def handler(event, context):
    volume_name = event["volume_name"]
    snapshot_name = event["snapshot_name"]
    alias = event["s3ap_alias"]
    max_workers = int(event.get("max_workers", 32))

    s3 = boto3.client("s3", config=USER_AGENT_CONFIG)
    prefix = f".snapshot/{snapshot_name}/"

    # Paginate once and collect both subdirectories (CommonPrefixes)
    # and any root-level files (Contents) in the same pass.
    paginator = s3.get_paginator("list_objects_v2")
    top_dirs = []
    root_files = []
    for page in paginator.paginate(Bucket=alias, Prefix=prefix, Delimiter="/"):
        for cp in page.get("CommonPrefixes") or []:
            top_dirs.append(cp["Prefix"])
        for obj in page.get("Contents") or []:
            root_files.append(obj["Key"])

    logger.info("Found %d top-level dirs + %d root files",
                len(top_dirs), len(root_files))

    # Round-robin into worker batches
    worker_count = min(max_workers, max(1, len(top_dirs)))
    batches = [{"worker_id": f"{i:02d}", "prefixes": []} for i in range(worker_count)]
    for i, d in enumerate(top_dirs):
        batches[i % worker_count]["prefixes"].append(d)

    # Put any loose root files on worker 00 as literal paths to process
    # (workers treat an entry ending in / as a prefix, otherwise a single key)
    if root_files:
        # Append as a special entry: the root itself (so the worker would
        # handle files at the root). For this demo we don't handle the
        # root-files case; real product should add a separate task type.
        logger.warning("%d root-level files not handled in this worker batch",
                       len(root_files))

    # Drop empty batches
    batches = [b for b in batches if b["prefixes"]]

    scan_id = f"{volume_name}_{snapshot_name}"
    scan_date = dt.datetime.now(dt.timezone.utc).date().isoformat()
    logger.info("scan_id=%s, scan_date=%s, %d batches", scan_id, scan_date, len(batches))

    return {
        "scan_id": scan_id,
        "scan_date": scan_date,
        "volume_name": volume_name,
        "snapshot_name": snapshot_name,
        "s3ap_alias": alias,
        "batches": batches,
    }
