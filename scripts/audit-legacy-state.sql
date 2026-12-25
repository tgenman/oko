-- Read-only aggregate inventory of leftovers planned for removal.
-- Returns names and counts only: no titles, URLs, identifiers or contents.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT 'history: deferred events' AS item, count(*) AS rows FROM history_deferred_events
UNION ALL SELECT 'history: selection is not a JSON object', count(*) FROM initial_history
 WHERE selection IS NULL OR NOT pg_input_is_valid(selection,'jsonb')
    OR CASE WHEN pg_input_is_valid(selection,'jsonb') THEN jsonb_typeof(selection::jsonb)<>'object' END
UNION ALL SELECT 'history: no owning feed', count(*) FROM initial_history h
 WHERE NOT EXISTS (SELECT 1 FROM feeds f WHERE f.id=h.feed)
UNION ALL SELECT 'history: feed expects a missing row', count(*) FROM feeds f
 WHERE f.initial_history_expected AND NOT EXISTS (SELECT 1 FROM initial_history h WHERE h.feed=f.id)
UNION ALL SELECT 'history: run differs from the feed', count(*) FROM initial_history h JOIN feeds f ON f.id=h.feed
 WHERE CASE WHEN pg_input_is_valid(h.selection,'jsonb') THEN nullif(h.selection::jsonb->>'run','') END
    IS DISTINCT FROM nullif(f.initial_history_run,'')
UNION ALL SELECT 'reader_problems: current', count(*) FROM reader_problems WHERE finished IS NULL
UNION ALL SELECT 'reader_problems: finished or reserved', count(*) FROM reader_problems WHERE finished IS NOT NULL
UNION ALL SELECT 'publications', count(*) FROM publications
ORDER BY 1;
COMMIT;
