-- FSx ONTAP metadata catalog: File count by age bucket
-- Purpose: classic storage heat-map — how much of my data is cold?

SELECT
    volume_name,
    CASE
        WHEN age_days IS NULL   THEN 'unknown'
        WHEN age_days <= 30     THEN '0-30d'
        WHEN age_days <= 90     THEN '31-90d'
        WHEN age_days <= 365    THEN '91-365d'
        WHEN age_days <= 730    THEN '1-2y'
        WHEN age_days <= 1825   THEN '2-5y'
        ELSE                         '>5y'
    END                          AS age_bucket,
    COUNT(*)                     AS file_count,
    SUM(size_bytes)              AS total_bytes,
    ROUND(SUM(size_bytes)/POWER(1024, 3), 2) AS total_gib
FROM
    "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE
    dt = CURRENT_DATE
GROUP BY
    volume_name, 2
ORDER BY
    volume_name,
    -- Sort buckets chronologically rather than alphabetically.
    CASE age_bucket
        WHEN '0-30d'   THEN 1
        WHEN '31-90d'  THEN 2
        WHEN '91-365d' THEN 3
        WHEN '1-2y'    THEN 4
        WHEN '2-5y'    THEN 5
        WHEN '>5y'     THEN 6
        ELSE                7
    END;
