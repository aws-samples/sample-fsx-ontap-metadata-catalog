"""FSx ONTAP catalog worker Lambda.

Scans a batch of prefixes under a snapshot and writes a single Parquet
file to a staging location. Returns the S3 key so the committer can
include it in the final Iceberg append.

Event (one Map-state item):
{
  "scan_id":       "vol_fsx-ontap-catalog-2026-05-08T...",
  "volume_name":   "fsx-ontap-catalog-phase0",
  "snapshot_name": "fsx-ontap-catalog-2026-05-08T...",
  "s3ap_alias":    "fsx-ontap-catalog-phase0-...-ext-s3alias",
  "worker_id":     "00",
  "prefixes":      [".snapshot/<snap>/folder_00/", ...]
}

Returns:
{
  "worker_id": "00",
  "rows": 12345,
  "parquet_key": "staging/scan_id=.../worker=00.parquet",
  "list_ms": 123
}
"""
import datetime as dt
import io
import logging
import os
import time

import boto3
from botocore.config import Config
import pyarrow as pa
import pyarrow.parquet as pq

logger = logging.getLogger()
logger.setLevel(logging.INFO)

STAGING_BUCKET = os.environ["STAGING_BUCKET"]
MAX_KEYS = int(os.environ.get("MAX_KEYS", "1000"))

USER_AGENT_CONFIG = Config(
    user_agent_extra="fsx-ontap-catalog/worker/1.0",
)


def _row(volume_name, snapshot_name, obj, scan_date):
    key = obj["Key"]
    snap_prefix = f".snapshot/{snapshot_name}/"
    path = "/" + key[len(snap_prefix):] if key.startswith(snap_prefix) else "/" + key

    parent, _, name = path.rpartition("/")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else None
    parts = [p for p in path.split("/") if p]
    top_folder = parts[0] if parts else ""
    depth = len(parts)

    mtime = obj["LastModified"]
    mtime_naive = mtime.replace(tzinfo=None) if mtime else None
    age_days = (scan_date - mtime.date()).days if mtime else None

    return {
        "volume_name": volume_name,
        "dt": scan_date,
        "snapshot_name": snapshot_name,
        "path": path,
        "parent_dir": parent or "/",
        "name": name,
        "extension": ext,
        "top_folder": top_folder,
        "depth": depth,
        "size_bytes": obj["Size"],
        "mtime": mtime_naive,
        "etag": obj.get("ETag", "").strip('"'),
        "storage_class": obj.get("StorageClass", ""),
        "age_days": age_days,
    }


# Arrow schema must match the Iceberg schema in files_table_schema.json.
# Order matters so the Parquet is mergeable.
SCHEMA = pa.schema([
    pa.field("volume_name",   pa.string(), nullable=False),
    pa.field("dt",            pa.date32(), nullable=False),
    pa.field("snapshot_name", pa.string(), nullable=False),
    pa.field("path",          pa.string(), nullable=False),
    pa.field("parent_dir",    pa.string()),
    pa.field("name",          pa.string()),
    pa.field("extension",     pa.string()),
    pa.field("top_folder",    pa.string()),
    pa.field("depth",         pa.int32()),
    pa.field("size_bytes",    pa.int64()),
    pa.field("mtime",         pa.timestamp("us")),
    pa.field("etag",          pa.string()),
    pa.field("storage_class", pa.string()),
    pa.field("age_days",      pa.int32()),
])


def handler(event, context):
    t0 = time.time()
    scan_id = event["scan_id"]
    volume_name = event["volume_name"]
    snapshot_name = event["snapshot_name"]
    alias = event["s3ap_alias"]
    worker_id = event["worker_id"]
    prefixes = event["prefixes"]

    logger.info("worker %s scanning %d prefixes under %s",
                worker_id, len(prefixes), snapshot_name)

    scan_date = dt.date.fromisoformat(event["scan_date"])
    s3ap = boto3.client("s3", config=USER_AGENT_CONFIG)
    s3_staging = boto3.client("s3")
    rows = []

    paginator = s3ap.get_paginator("list_objects_v2")
    for pfx in prefixes:
        for page in paginator.paginate(Bucket=alias, Prefix=pfx, MaxKeys=MAX_KEYS):
            for obj in page.get("Contents") or []:
                rows.append(_row(volume_name, snapshot_name, obj, scan_date))

    t_list = time.time()
    logger.info("worker %s listed %d rows in %.1fs", worker_id, len(rows), t_list - t0)

    if not rows:
        return {"worker_id": worker_id, "rows": 0, "parquet_key": None,
                "list_ms": int((t_list - t0) * 1000)}

    # Build Arrow table and write Parquet to staging
    arrow_tbl = pa.Table.from_pylist(rows, schema=SCHEMA)
    buf = io.BytesIO()
    pq.write_table(arrow_tbl, buf, compression="zstd")
    buf.seek(0)
    parquet_key = f"staging/scan_id={scan_id}/worker={worker_id}.parquet"
    s3_staging.put_object(Bucket=STAGING_BUCKET, Key=parquet_key, Body=buf.read())

    t_done = time.time()
    logger.info("worker %s wrote %d rows to s3://%s/%s in %.1fs total",
                worker_id, len(rows), STAGING_BUCKET, parquet_key, t_done - t0)

    return {
        "worker_id": worker_id,
        "rows": len(rows),
        "parquet_key": parquet_key,
        "staging_bucket": STAGING_BUCKET,
        "list_ms": int((t_list - t0) * 1000),
        "total_ms": int((t_done - t0) * 1000),
    }
