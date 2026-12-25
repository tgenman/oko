-- Remove leftovers of physical deletion, Telegram accounts and browser presence.
-- Viewing and feed removal have kept data since release 7e27b5a4; nothing creates
-- these Jobs. An unfinished old cleanup is abandoned and what survived is kept.
UPDATE feeds SET deleted=true,connection='needs_connection' WHERE connection='deleting';
DELETE FROM jobs WHERE kind IN ('delete','feed-delete','read');
DELETE FROM reader_problems WHERE CASE WHEN pg_input_is_valid(body,'jsonb')
    THEN body::jsonb->>'operation' IN ('producer:delete','producer:feed-delete','producer:read') END;

DROP INDEX jobs_cleanup_feed, jobs_delete_problem_recovery, jobs_deletion_extra_recovery, jobs_read_problem_recovery, jobs_running_delete_problem, reader_delete_problem_identity, reader_read_problem_objects_gin, jobs_unmanaged_problems, source_unowned_recovery;

ALTER TABLE jobs DROP COLUMN deletion_extra_owned,
    DROP CONSTRAINT jobs_kind_allowed,
    ADD CONSTRAINT jobs_kind_allowed CHECK (kind IN ('discover','fetch','rebuild','download_media','filter','theses'));

CREATE INDEX jobs_unmanaged_problems ON jobs USING btree (kind, item) WHERE ((kind IS DISTINCT FROM 'discover'::text) AND (reason_code IS DISTINCT FROM 'processor-config'::text) AND (NOT ((NOT (kind IS DISTINCT FROM 'fetch'::text)) AND (item IS NOT NULL) AND (item <> ''::text) AND (reason_code IS NOT NULL) AND (reason_code !~~ 'source-%'::text) AND (reason_code <> ALL (ARRAY['codex-choice'::text, 'ai-permission'::text, 'youtube-admission'::text, 'processor-config'::text, 'identity-unconfirmed'::text, 'profile_not_configured'::text, 'profile_unavailable'::text, 'account_identity_mismatch'::text])) AND (NOT fetch_null_ambiguous))) AND ((reason_code IS NOT NULL) OR (reason_message IS NOT NULL)) AND (NOT ((NOT (kind IS DISTINCT FROM 'download_media'::text)) AND (item IS NOT NULL) AND (item <> ''::text) AND (reason_code IS NOT NULL) AND (reason_code !~~ 'source-%'::text) AND (reason_code <> ALL (ARRAY['codex-choice'::text, 'ai-permission'::text, 'youtube-admission'::text, 'processor-config'::text, 'identity-unconfirmed'::text, 'profile_not_configured'::text, 'profile_unavailable'::text, 'account_identity_mismatch'::text])))) AND (NOT (((NOT (kind IS DISTINCT FROM 'filter'::text)) OR (NOT (kind IS DISTINCT FROM 'theses'::text))) AND (item IS NOT NULL) AND (item <> ''::text) AND ((reason_code = ''::text) OR ((reason_code IS NULL) AND (reason_message IS NOT NULL)) OR ((reason_code IS NOT NULL) AND (reason_code <> ''::text) AND (reason_code !~~ 'source-%'::text) AND (reason_code <> ALL (ARRAY['codex-choice'::text, 'ai-permission'::text, 'youtube-admission'::text, 'processor-config'::text, 'identity-unconfirmed'::text, 'profile_not_configured'::text, 'profile_unavailable'::text, 'account_identity_mismatch'::text])))))) AND (NOT ((kind = ANY (ARRAY['fetch'::text, 'download_media'::text, 'filter'::text, 'theses'::text])) AND (reason_code IS NOT NULL) AND (reason_code ~~ 'source-%'::text) AND source_event_owned)) AND (NOT ((NOT (kind IS DISTINCT FROM 'fetch'::text)) AND (reason_code IS NULL) AND (reason_message IS NOT NULL) AND fetch_null_owned)) AND (reason_code IS DISTINCT FROM 'youtube-admission'::text) AND (NOT ((NOT (kind IS DISTINCT FROM 'download_media'::text)) AND subtitle_event_owned)) AND (NOT ((NOT (kind IS DISTINCT FROM 'fetch'::text)) AND (reason_code = 'identity-unconfirmed'::text) AND identity_event_owned)));

CREATE INDEX source_unowned_recovery ON jobs USING btree (id) WHERE ((kind = ANY (ARRAY['fetch'::text, 'download_media'::text, 'filter'::text, 'theses'::text])) AND (reason_code ~~ 'source-%'::text) AND (source_event_owned = false));

DROP TABLE telegram_profiles, telegram_read_members, telegram_read_state;

ALTER TABLE feeds DROP COLUMN read_history, DROP COLUMN auto_read, DROP COLUMN telegram_account,
    DROP COLUMN interval_seconds;
