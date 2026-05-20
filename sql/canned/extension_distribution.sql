-- FSx ONTAP metadata catalog: Extension distribution
-- Purpose: which file types account for capacity?

SELECT
    volume_name,
    COALESCE(extension, '(none)')   AS extension,
    COUNT(*)                        AS file_count,
    SUM(size_bytes)                 AS total_bytes,
    ROUND(SUM(size_bytes)/POWER(1024, 3), 2)   AS total_gib
FROM
    "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE
    dt = CURRENT_DATE
GROUP BY
    volume_name, extension
ORDER BY
    total_bytes DESC
LIMIT 100;
