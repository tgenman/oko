-- Read-only aggregate inventory of publications and current history membership.
-- Returns names and counts only: no titles, URLs, identifiers or contents.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT 'history: members' AS item, count(*) AS rows FROM history_members
UNION ALL SELECT 'publications', count(*) FROM publications
ORDER BY 1;
COMMIT;
