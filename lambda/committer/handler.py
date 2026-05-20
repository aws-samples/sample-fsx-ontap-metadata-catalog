"""FSx ONTAP catalog committer Lambda.

Runs after all worker Lambdas in the Map state complete. Collects their
Parquet file keys, reads each back, concatenates into one Arrow table,
performs the idempotent `delete(volume_name=X, dt=today) + append` as a
single Iceberg transaction. Then cleans up the staging Parquet files.
"""
import datetime as dt
import io
import logging
import os
import time

import boto3
import pyarrow as pa
import pyarrow.parquet as pq

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "us-east-1")
TABLE_BUCKET_ARN = os.environ["TABLE_BUCKET_ARN"]
NAMESPACE = os.environ.get("NAMESPACE", "catalog")
TABLE_NAME = os.environ.get("TABLE_NAME", "files")
STAGING_BUCKET = os.environ["STAGING_BUCKET"]


def _load_catalog():
    from pyiceberg.catalog import load_catalog
    return load_catalog(
        "fsx-ontap-metadata-catalog",
        **{
            "type": "rest",
            "warehouse": TABLE_BUCKET_ARN,
            "uri": f"https://s3tables.{REGION}.amazonaws.com/iceberg",
            "rest.sigv4-enabled": "true",
            "rest.signing-name": "s3tables",
            "rest.signing-region": REGION,
        },
    )


def _unwrap(item):
    # Step-Functions Map may wrap with {"Payload": ...}; handle both
    if isinstance(item, dict) and "Payload" in item:
        return item["Payload"]
    return item


def handler(event, context):
    t0 = time.time()
    volume_name = event["volume_name"]
    # scan_date is computed once by the coordinator and threaded through
    # the state machine to both workers and committer, so all three
    # agree on the partition value even if the scan spans midnight UTC.
    scan_date = dt.date.fromisoformat(event["scan_date"])
    worker_results = [_unwrap(r) for r in event["worker_results"]]
    parquet_keys = [r["parquet_key"] for r in worker_results if r.get("parquet_key")]
    total_rows_reported = sum(r.get("rows", 0) for r in worker_results)
    logger.info("committer: %d workers, %d parquet files, %d reported rows",
                len(worker_results), len(parquet_keys), total_rows_reported)

    if not parquet_keys:
        logger.info("no parquet files — nothing to commit")
        # Match the keys the state machine's result_selector reads from
        # this Lambda's output (rows_committed, files_merged, total_ms).
        return {"rows_committed": 0, "files_merged": 0, "total_ms": 0}

    s3 = boto3.client("s3")
    tables = []
    for key in parquet_keys:
        obj = s3.get_object(Bucket=STAGING_BUCKET, Key=key)
        buf = io.BytesIO(obj["Body"].read())
        tables.append(pq.read_table(buf))

    arrow_tbl = pa.concat_tables(tables)
    logger.info("merged %d parquet files → %d rows", len(tables), arrow_tbl.num_rows)

    t_read = time.time()

    catalog = _load_catalog()
    table = catalog.load_table(f"{NAMESPACE}.{TABLE_NAME}")

    # Atomic delete-then-append in a single Iceberg transaction. If
    # this Lambda fails or times out before the transaction commits,
    # the table is left in its pre-scan state — no partial writes.
    from pyiceberg.expressions import And, EqualTo
    filt = And(EqualTo("volume_name", volume_name), EqualTo("dt", scan_date))
    with table.transaction() as tx:
        tx.delete(filt)
        tx.append(arrow_tbl)
    t_commit = time.time()

    for key in parquet_keys:
        try:
            s3.delete_object(Bucket=STAGING_BUCKET, Key=key)
        except Exception as e:
            logger.warning("staging cleanup failed for %s: %s", key, e)

    logger.info("commit done: %d rows in %.1fs (read %.1fs + commit %.1fs)",
                arrow_tbl.num_rows, t_commit - t0, t_read - t0, t_commit - t_read)

    return {
        "rows_committed": arrow_tbl.num_rows,
        "read_ms": int((t_read - t0) * 1000),
        "commit_ms": int((t_commit - t_read) * 1000),
        "total_ms": int((t_commit - t0) * 1000),
        "files_merged": len(tables),
    }
