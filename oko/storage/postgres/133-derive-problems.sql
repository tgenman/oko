-- Current problems are computed from Jobs. The only stored fact is when a Job
-- started having its present reason; every other copy is removed.
ALTER TABLE jobs ADD COLUMN problem_since double precision;

-- Read the old bodies once. Damaged or unrelated records cannot establish a start.
WITH starts AS (
    SELECT ref.id, min(p.created) AS started
    FROM reader_problems p
    CROSS JOIN LATERAL (SELECT CASE WHEN pg_input_is_valid(p.body,'jsonb') THEN p.body::jsonb END AS body) saved
    CROSS JOIN LATERAL (VALUES (saved.body->>'fetch_job_id'),(saved.body->>'media_job_id'),
                               (saved.body->>'processing_job_id')) ref(id)
    WHERE p.finished IS NULL AND ref.id IS NOT NULL
    GROUP BY ref.id
)
UPDATE jobs j SET problem_since=coalesce(starts.started,j.queued_wall,extract(epoch FROM statement_timestamp()))
FROM (SELECT id FROM jobs) candidate LEFT JOIN starts ON starts.id=candidate.id::text
WHERE j.id=candidate.id AND (j.status IN ('failed','unavailable')
    OR (j.status IN ('pending','running','blocked') AND (j.reason_code IS NOT NULL OR j.reason_message IS NOT NULL))
    OR (j.kind='fetch' AND j.status='done' AND j.reason_code IS NOT NULL AND j.reason_message IS NOT NULL));

-- An interrupted command has an unknown outcome; no separate record repeats it.
UPDATE reader_action_results SET result='unknown' WHERE result='pending';

ALTER TABLE youtube_access ADD COLUMN blocked_since double precision;
UPDATE youtube_access y SET blocked_since=p.created FROM reader_problems p
WHERE y.youtube_admission_problem_id=p.id AND p.finished IS NULL AND y.blocked_until>0;

DROP TABLE reader_problems;

DROP INDEX feeds_incomplete_youtube, feeds_youtube_recovery, media_subtitle_problem_lookup,
    source_recovery_markers, source_youtube_timed, state_fetch_null_protected, state_subtitle_reservation,
    state_youtube_fetch_reservation;
DROP INDEX jobs_discover_problem_feed, jobs_discover_problem_recovery, jobs_fetch_feed_wait,
    jobs_fetch_identity_feed, jobs_fetch_identity_recovery, jobs_fetch_null_recovery, jobs_fetch_problem_recovery,
    jobs_fetch_without_reason, jobs_incomplete_caption_pending, jobs_incomplete_profile_event,
    jobs_incomplete_youtube_fetch_error, jobs_incomplete_youtube_media_error, jobs_incomplete_youtube_sensitive,
    jobs_media_null_recovery, jobs_media_problem_recovery, jobs_media_without_reason, jobs_problems,
    jobs_processing_problem_recovery, jobs_processing_without_reason, jobs_processor_code, jobs_processor_visible,
    jobs_subtitle_event_owned, jobs_subtitle_profile_recovery, jobs_subtitle_unowned, jobs_unmanaged_problems,
    jobs_youtube_admission_candidate, jobs_youtube_admission_feed, jobs_youtube_admission_objects,
    jobs_youtube_admission_recovery, jobs_youtube_admission_unknown, jobs_youtube_fetch_sensitive,
    jobs_youtube_fetch_sensitive_item, jobs_youtube_null_feed, jobs_youtube_null_item, source_group_jobs_feed,
    source_unowned_recovery;

ALTER TABLE jobs DROP COLUMN processor_visible, DROP COLUMN processor_caption, DROP COLUMN source_event_owned,
    DROP COLUMN incomplete_youtube_sensitive, DROP COLUMN fetch_null_owned, DROP COLUMN fetch_null_ambiguous,
    DROP COLUMN youtube_admission_candidate, DROP COLUMN youtube_admission_objects,
    DROP COLUMN youtube_admission_unknown, DROP COLUMN youtube_admission_forgotten_item,
    DROP COLUMN subtitle_event_owned, DROP COLUMN identity_event_owned, DROP COLUMN fetch_youtube_sensitive,
    DROP COLUMN media_null_owned;

ALTER TABLE youtube_access DROP COLUMN processor_reservation_id, DROP COLUMN youtube_admission_problem_id,
    DROP COLUMN youtube_admission_recovered;

DELETE FROM state WHERE key ~ '^[a-z-]+-recovered-v[0-9]+$'
    OR key IN ('experimental-incomplete-groups-v1','experimental-incomplete-problems-v1','fetch-delete-legacy-finished-v1')
    OR key ~ '^(fetch-null-protected|subtitle:reservation|youtube-fetch:reservation|incomplete:reservation-group|source-youtube-timed|source-recovery-seen):';

CREATE INDEX jobs_problems ON jobs USING btree (id) WHERE (status IN ('failed','unavailable')
    OR (status IN ('pending','running','blocked') AND (reason_code IS NOT NULL OR reason_message IS NOT NULL))
    OR (kind='fetch' AND status='done' AND reason_code IS NOT NULL AND reason_message IS NOT NULL));
CREATE INDEX media_files_unready ON media_files USING btree (publication_id) WHERE (status <> 'ready');
