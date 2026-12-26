DELETE FROM settings WHERE field = 'processor';
DELETE FROM state WHERE key = 'processor:llamacpp';

UPDATE jobs
SET input_snapshot = (input_snapshot - 'public_processor') #- '{rules,processor}'
WHERE kind IN ('filter', 'theses')
  AND (input_snapshot ? 'public_processor' OR input_snapshot->'rules' ? 'processor');

UPDATE jobs
SET execution_settings = CASE WHEN execution_settings #>> '{parameters,processor}' = 'codex'
                              THEN execution_settings #- '{parameters,processor}' END
WHERE kind IN ('filter', 'theses') AND execution_settings->'parameters' ? 'processor';

UPDATE jobs
SET reason_code = NULL, reason_message = NULL, problem_since = NULL,
    payload = payload - 'preclaim_blocked',
    next = CASE WHEN status = 'pending' AND wait_scope IS NULL THEN 0 ELSE next END
WHERE kind IN ('filter', 'theses') AND reason_code = 'processor-config';
