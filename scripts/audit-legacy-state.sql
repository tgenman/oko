-- Read-only aggregate inventory of leftovers planned for removal.
-- Returns names and counts only: no titles, URLs, identifiers or contents.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT 'jobs: '||kind||' / '||status AS item, count(*) AS rows FROM jobs
 WHERE kind IN ('delete','feed-delete','read') GROUP BY kind,status
UNION ALL SELECT 'feeds: connection deleting', count(*) FROM feeds WHERE connection='deleting'
UNION ALL SELECT 'telegram_profiles', count(*) FROM telegram_profiles
UNION ALL SELECT 'telegram_read_members', count(*) FROM telegram_read_members
UNION ALL SELECT 'telegram_read_state', count(*) FROM telegram_read_state
UNION ALL SELECT 'history: deferred events', count(*) FROM history_deferred_events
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
