-- FSx ONTAP metadata catalog: Top folders by size
-- Purpose: which top-level folders are consuming the most storage on each volume?
-- Usage: great for "where did all my space go" questions.

SELECT
    volume_name,
    top_folder,
    COUNT(*)                        AS file_count,
    SUM(size_bytes)                 AS total_bytes,
    ROUND(SUM(size_bytes)/POWER(1024, 3), 2)   AS total_gib,
    ROUND(AVG(size_bytes)/POWER(1024, 2), 2)   AS avg_mib
FROM
    "s3tablescatalog/fsx-ontap-metadata-catalog".catalog.files
WHERE
    dt = CURRENT_DATE
GROUP BY
    volume_name, top_folder
ORDER BY
    total_bytes DESC;
