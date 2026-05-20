-- FSx ONTAP metadata catalog: Per-volume totals
-- Purpose: high-level status board — files, size, extensions per volume.

SELECT
    volume_name,
    COUNT(*)                            AS file_count,
    ROUND(SUM(size_bytes)/POWER(1024, 4), 3)      AS total_tib,
    COUNT(DISTINCT extension)           AS unique_extensions,
    COUNT(DISTINCT top_folder)          AS top_level_folders,
    MAX(mtime)                          AS most_recent_mtime,
    MIN(mtime)                          AS oldest_mtime,
    dt                                  AS catalog_date
FROM
    "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE
    dt = CURRENT_DATE
GROUP BY
    volume_name, dt
ORDER BY
    total_tib DESC;
