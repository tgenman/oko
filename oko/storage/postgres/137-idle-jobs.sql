-- A raw binding used to be an alternative to jsonb, never a second copy.
DO $$
BEGIN
    IF EXISTS (SELECT FROM telegram_bindings WHERE indexed_role IS NOT NULL
               OR (binding_raw IS NOT NULL AND NOT pg_input_is_valid(binding_raw,'jsonb'))) THEN
        RAISE EXCEPTION '137: unsupported Telegram role or binding cannot be represented as jsonb';
    END IF;
    IF EXISTS (SELECT FROM jobs WHERE manual_once AND kind <> 'fetch') THEN
        RAISE EXCEPTION '137: unexpected manual download';
    END IF;
    IF EXISTS (SELECT FROM feeds WHERE enabled <> 1 OR adapter NOT IN ('','telegram_web_adapter','rss_adapter','youtube_adapter')) THEN
        RAISE EXCEPTION '137: disabled feed or unknown adapter';
    END IF;
END $$;

ALTER TABLE telegram_bindings DROP CONSTRAINT telegram_binding_one_representation;
UPDATE telegram_bindings SET binding=binding_raw::jsonb WHERE binding_raw IS NOT NULL;
ALTER TABLE telegram_bindings ALTER COLUMN binding SET NOT NULL, DROP COLUMN binding_raw, DROP COLUMN indexed_role;
ALTER TABLE feeds DROP COLUMN enabled, DROP COLUMN adapter, DROP COLUMN telegram_username, DROP COLUMN config;

DELETE FROM state WHERE key IN ('publication-pipeline','journal-index-version','job-dispatch-generation')
    OR key LIKE 'migration:053:%';

DELETE FROM jobs WHERE status='cancelled' AND (
    (kind IN ('fetch','filter','theses','rebuild') AND NOT EXISTS (SELECT FROM publications p WHERE p.id=jobs.item))
    OR (kind='download_media' AND NOT EXISTS (SELECT FROM media_files m WHERE m.id=jobs.item)));

DELETE FROM jobs WHERE reason_code IS NULL AND reason_message IS NULL AND (
    (status='done' AND kind IN ('fetch','download_media'))
    OR (status='blocked' AND kind IN ('filter','theses') AND wait_scope IS NULL AND NOT payload ? 'preclaim_blocked'));

UPDATE jobs SET payload=payload-'historical_external_media_reason' WHERE payload ? 'historical_external_media_reason';

DO $$
BEGIN
    IF EXISTS (SELECT FROM jobs j WHERE j.kind='download_media'
               AND NOT EXISTS (SELECT FROM media_files m WHERE m.id=j.item)) THEN
        RAISE EXCEPTION '137: download job without media file';
    END IF;
END $$;

-- Only publication jobs have this owner. Media rows are replaced as a set,
-- so their owner explicitly removes jobs for the IDs it did not retain.
DROP INDEX jobs_processing_input_backfill;
ALTER TABLE jobs DROP COLUMN manual_once, DROP COLUMN execution_settings, ALTER COLUMN item SET NOT NULL,
    ADD CONSTRAINT jobs_blocked_reason CHECK (status <> 'blocked' OR reason_code IS NOT NULL OR reason_message IS NOT NULL
        OR wait_scope IS NOT NULL OR payload ? 'preclaim_blocked'),
    ADD CONSTRAINT jobs_processing_revision CHECK (kind NOT IN ('filter','theses') OR input_snapshot IS NULL
        OR coalesce(jsonb_typeof(payload->'input_revision')='string' AND payload->>'input_revision'<>'',false)),
    ADD COLUMN publication_id text GENERATED ALWAYS AS
        (CASE WHEN kind IN ('fetch','filter','theses','rebuild') THEN item END) STORED;
ALTER TABLE jobs ADD CONSTRAINT jobs_publication_owner FOREIGN KEY (publication_id) REFERENCES publications(id) ON DELETE CASCADE;
