-- FSx ONTAP metadata catalog: Top 100 largest files
-- Purpose: the "what's the biggest file on my volume" starter question.

SELECT
    volume_name,
    path,
    ROUND(size_bytes/POWER(1024, 3), 3) AS size_gib,
    mtime,
    age_days
FROM
    "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE
    dt = CURRENT_DATE
ORDER BY
    size_bytes DESC
LIMIT 100;
