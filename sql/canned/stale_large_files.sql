-- FSx ONTAP metadata catalog: Stale large files
-- Purpose: find files larger than 100 MiB that haven't been modified in > 1 year
-- Usage: shows top 1000 candidates for archival, ordered by size descending.

SELECT
    volume_name,
    path,
    size_bytes,
    ROUND(size_bytes / POWER(1024, 2), 1) AS size_mib,
    age_days,
    mtime
FROM
    "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE
    dt = CURRENT_DATE
    AND size_bytes > 100 * 1024 * 1024
    AND age_days > 365
ORDER BY
    size_bytes DESC
LIMIT 1000;
