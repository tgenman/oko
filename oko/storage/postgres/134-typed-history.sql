-- Validate the old owners before removing their duplicate run markers.
DO $$
DECLARE bad_feed text;
BEGIN
    IF EXISTS (SELECT FROM history_deferred_events) THEN
        RAISE EXCEPTION '134: resolve deferred history events before migrating';
    END IF;
    SELECT f.id INTO bad_feed FROM feeds f LEFT JOIN initial_history h ON h.feed=f.id
    WHERE h.feed IS NULL AND (f.initial_history_expected OR f.initial_history_run IS NOT NULL) LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION '134: missing expected initial history for feed %', bad_feed;
    END IF;
    SELECT feed INTO bad_feed FROM initial_history
    WHERE selection IS NULL OR NOT pg_input_is_valid(selection,'jsonb')
       OR frozen NOT IN (0,1) OR paused NOT IN (0,1) OR scan_complete NOT IN (0,1)
       OR frozen IS NULL OR paused IS NULL OR scan_complete IS NULL LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION '134: invalid history selection or flags for feed %', bad_feed;
    END IF;
    -- Old physical cleanup left missing publications in completed selections.
    -- An absent owner or a missing publication in an unfinished scan is unexpected.
    SELECT m.feed INTO bad_feed FROM history_members m
    LEFT JOIN initial_history h ON h.feed=m.feed
    WHERE h.feed IS NULL OR m.item='' LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION '134: history member without its history or item ID for feed %', bad_feed;
    END IF;
    SELECT m.feed INTO bad_feed FROM history_members m JOIN initial_history h ON h.feed=m.feed
    WHERE (h.frozen<>1 OR h.scan_complete<>1)
      AND NOT EXISTS (SELECT FROM publications p WHERE p.id=m.item) LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION '134: missing publication in unfinished history for feed %', bad_feed;
    END IF;
    SELECT feed INTO bad_feed FROM history_members
    WHERE outcome IS NULL OR outcome NOT IN ('pending','retrying','unavailable','loaded','incomplete','viewed') LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION '134: unexpected history member outcome for feed %', bad_feed;
    END IF;
END $$;

CREATE TEMP TABLE history_input ON COMMIT DROP AS
SELECT h.feed,h.selection::jsonb AS s,f.initial_history_run AS marker
FROM initial_history h LEFT JOIN feeds f ON f.id=h.feed;

DO $$
DECLARE bad_feed text;
BEGIN
    SELECT feed INTO bad_feed FROM history_input
    WHERE jsonb_typeof(s) <> 'object'
       OR s - ARRAY['mode','count','since','date','timezone','run','resume','restore_unread',
                    'requests','warnings','discovery_error','discovery_retry_at','waiting','stop_reason','cancelled'] <> '{}'
       OR s->>'mode' IS DISTINCT FROM 'count'
       -- Count is the only supported selection. Never discard an active boundary.
       OR s->>'date' IS NOT NULL OR s->>'since' IS NOT NULL
       OR (s->>'timezone' IS NOT NULL AND s->>'timezone'<>'UTC')
       OR jsonb_typeof(s->'count') IS DISTINCT FROM 'number'
       OR s->>'count' !~ '^[1-9][0-9]*$'
       OR s->>'run' IS DISTINCT FROM marker
       OR EXISTS (
            SELECT FROM jsonb_each(s) e WHERE
            CASE
                WHEN key IN ('run','mode') THEN jsonb_typeof(value)<>'string'
                WHEN key IN ('discovery_error','stop_reason') THEN jsonb_typeof(value) NOT IN ('string','null')
                WHEN key='discovery_retry_at' THEN jsonb_typeof(value) NOT IN ('number','null')
                WHEN key IN ('requests','resume') THEN jsonb_typeof(value)<>'number' OR value::text !~ '^[0-9]+$'
                WHEN key IN ('waiting','restore_unread','cancelled') THEN jsonb_typeof(value)<>'boolean'
                WHEN key='warnings' THEN jsonb_typeof(value)<>'array'
                ELSE false END)
    LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION '134: unexpected selection fields, types or run for feed %', bad_feed;
    END IF;
END $$;

ALTER TABLE initial_history
    ADD FOREIGN KEY (feed) REFERENCES feeds(id),
    ADD CHECK (feed <> ''),
    ADD COLUMN requested numeric,
    -- Cursors created before random run IDs use 'initial'.
    ADD COLUMN run text NOT NULL DEFAULT 'initial' CHECK (length(run) BETWEEN 1 AND 4096),
    ADD COLUMN resume bigint NOT NULL DEFAULT 0 CHECK (resume >= 0),
    ADD COLUMN restore_unread boolean NOT NULL DEFAULT false,
    ADD COLUMN requests bigint NOT NULL DEFAULT 0 CHECK (requests BETWEEN 0 AND 9007199254740991),
    ADD COLUMN warnings jsonb NOT NULL DEFAULT '[]' CHECK (
        jsonb_typeof(warnings)='array' AND NOT jsonb_path_exists(warnings, 'strict $[*] ? (@.type() != "string")')),
    ADD COLUMN discovery_error text,
    ADD COLUMN discovery_retry_at double precision CHECK (discovery_retry_at BETWEEN -62135596800 AND 253402300799),
    ADD COLUMN waiting boolean NOT NULL DEFAULT false,
    ADD COLUMN stop_reason text CHECK (stop_reason IN ('count_reached','date_boundary','no_continuation',
        'archive_end','request_failed','cycle','page_limit','ambiguous_continuation','cancelled')),
    ADD COLUMN cancelled boolean NOT NULL DEFAULT false,
    ALTER COLUMN frozen SET NOT NULL, ALTER COLUMN paused SET NOT NULL, ALTER COLUMN scan_complete SET NOT NULL,
    ADD CHECK (frozen IN (0,1)), ADD CHECK (paused IN (0,1)), ADD CHECK (scan_complete IN (0,1));

UPDATE initial_history h SET
    requested=(s->>'count')::numeric,
    run=coalesce(s->>'run','initial'),
    resume=coalesce((s->>'resume')::bigint,0), restore_unread=coalesce((s->>'restore_unread')::boolean,false),
    requests=coalesce((s->>'requests')::bigint,0), warnings=coalesce(s->'warnings','[]'),
    discovery_error=s->>'discovery_error', discovery_retry_at=(s->>'discovery_retry_at')::double precision,
    waiting=coalesce((s->>'waiting')::boolean,false), stop_reason=s->>'stop_reason',
    cancelled=coalesce((s->>'cancelled')::boolean,false)
FROM history_input i WHERE h.feed=i.feed;

ALTER TABLE initial_history
    ALTER COLUMN requested SET NOT NULL,
    ADD CHECK (requested >= 1 AND requested < '1e4096'::numeric AND scale(requested)=0),
    ADD CHECK (NOT cancelled OR (paused=1 AND NOT waiting AND stop_reason IS NOT DISTINCT FROM 'cancelled')),
    DROP COLUMN selection;

-- Only completed selections can reach this point with a purged publication.
DELETE FROM history_members m USING initial_history h
WHERE h.feed=m.feed AND h.frozen=1 AND h.scan_complete=1
  AND NOT EXISTS (SELECT FROM publications p WHERE p.id=m.item);

ALTER TABLE history_members
    ADD FOREIGN KEY (feed) REFERENCES initial_history(feed),
    ADD FOREIGN KEY (item) REFERENCES publications(id),
    ADD CHECK (item <> ''),
    DROP COLUMN outcome;
DROP TABLE history_deferred_events;
ALTER TABLE feeds DROP COLUMN initial_history_expected, DROP COLUMN initial_history_run,
    DROP COLUMN history_replay_after, DROP COLUMN initial_days;
