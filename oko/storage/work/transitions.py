from collections.abc import Callable

from oko.domain.job import Job
from oko.storage.database import Cursor, Database
from oko.storage.work.job_writes import execute, problem_since


def resume_codex(db: Database) -> Cursor:
    return execute(
        db,
        """UPDATE jobs SET next=0,reason_code=NULL,reason_message=NULL,problem_since=NULL
            WHERE kind IN ('filter','theses') AND status='pending' AND reason_code='codex-choice'
            AND wait_scope IS NULL""",
    )


def recover_download(db: Database, media_id: str | None) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,status) VALUES ('download_media',%s,'pending')
                    ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                      reason_code=NULL,reason_message=NULL,problem_since=NULL
                    WHERE jobs.status IN ('done','cancelled','failed','unavailable')""",
        (media_id,),
    )


def revision(db: Database, revision: str, kind: str, item: str) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET payload=jsonb_set(payload,'{input_revision}',to_jsonb(%s::text)) WHERE kind=%s AND item=%s",
        (revision, kind, item),
    )


def unblock(db: Database, kind: str, item: str) -> Cursor:
    return execute(
        db,
        """UPDATE jobs SET status='pending',
                        problem_since=CASE WHEN payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE problem_since END,
                        reason_code=CASE WHEN payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_code END,
                        reason_message=CASE WHEN payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_message END,
                        payload=(payload-'preclaim_blocked')
                        WHERE kind=%s AND item=%s AND status='blocked'""",
        (kind, item),
    )


def discard(db: Database, kind: str, items: list[str]) -> Cursor:
    return execute(db, 'DELETE FROM jobs WHERE kind=%s AND item=ANY(%s)', (kind, items))


def block(db: Database, kind: str, item: str) -> Cursor:
    return execute(db, "UPDATE jobs SET status='blocked' WHERE kind=%s AND item=%s AND status='pending'", (kind, item))


def cancel(db: Database, kind: str, item: str) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET status='cancelled', generation=generation+1, reason_code=NULL, reason_message=NULL, problem_since=NULL, input_snapshot=NULL WHERE kind=%s AND item=%s",
        (kind, item),
    )


def replace_stage(db: Database, kind: str, item: str, status: str, payload: str, snapshot: str, wall: float) -> Cursor:
    return execute(
        db,
        "INSERT INTO jobs (kind,item,status,payload,input_snapshot) VALUES (%s,%s,%s,%s::jsonb,%s::jsonb) ON CONFLICT (kind,item) DO UPDATE SET status=excluded.status,payload=excluded.payload,input_snapshot=excluded.input_snapshot,generation=jobs.generation+1,next=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,reason_code=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,problem_since=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END, reason_message=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END",
        (kind, item, status, payload, snapshot, wall, wall, wall, wall),
    )


def clear_input(db: Database, identity: int) -> Cursor:
    return db.execute('UPDATE jobs SET input_snapshot=NULL WHERE id=%s AND input_snapshot IS NOT NULL', (identity,))


def retry_stage(db: Database, signature: str, kind: str, item: str) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET status = 'pending' , input_snapshot=jsonb_build_object('input_hash',%s::text), next = CASE WHEN wait_scope IS NOT NULL THEN next ELSE 0 END , retry_at = CASE WHEN wait_scope IS NOT NULL THEN retry_at ELSE NULL END , reason_code = NULL , reason_message = NULL , problem_since = NULL , generation = generation + 1 WHERE kind = %s AND item = %s",
        (signature, kind, item),
    )


def batch(
    db: Database,
    kind: str,
    unblock: list[str],
    block: list[str],
    cancel: list[str],
    upsert: list[tuple[str, str, str, str]],
    wall_clock: Callable[[], float],
) -> None:
    if unblock:
        execute(
            db,
            """UPDATE jobs SET status='pending',
            problem_since=CASE WHEN reason_code = 'ai-permission' OR payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE problem_since END,
            reason_code=CASE WHEN reason_code = 'ai-permission' OR payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_code END,
            reason_message=CASE WHEN reason_code = 'ai-permission' OR payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_message END,
            next=CASE WHEN reason_code = 'ai-permission' AND wait_scope IS NULL THEN 0 ELSE next END,
            payload=(payload-'preclaim_blocked') WHERE kind=%s AND item=ANY(%s) AND status IN ('blocked','pending')""",
            (kind, unblock),
        )
    if block:
        execute(
            db,
            "UPDATE jobs SET status='blocked' WHERE kind=%s AND item=ANY(%s) AND status='pending'",
            (kind, block),
        )
    if cancel:
        execute(
            db,
            "UPDATE jobs SET status='cancelled',generation=generation+1,reason_code=NULL,reason_message=NULL,problem_since=NULL,input_snapshot=NULL WHERE kind=%s AND item=ANY(%s)",
            (kind, cancel),
        )
    if upsert:
        wall = wall_clock()
        execute(
            db,
            """INSERT INTO jobs(kind,item,status,payload,input_snapshot)
            SELECT %s,v.item,v.status,v.payload::jsonb,v.snapshot::jsonb
            FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[]) AS v(item,status,payload,snapshot)
            ON CONFLICT(kind,item) DO UPDATE SET status=excluded.status,payload=excluded.payload,input_snapshot=excluded.input_snapshot,
                generation=jobs.generation+1,
                next=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,
                reason_code=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,
                problem_since=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END,
                reason_message=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END""",
            (kind, *([row[index] for row in upsert] for index in range(4)), wall, wall, wall, wall),
        )


def finish(db: Database, job: Job, reason_code: str | None, reason_message: str | None, carries_reason: bool) -> Cursor:
    if job.kind in ('download_media', 'fetch') and reason_code is None and reason_message is None:
        return execute(
            db,
            "DELETE FROM jobs WHERE id=%s AND generation=%s AND status='running' AND kind=%s AND item=%s",
            (job.id, job.generation, job.kind, job.item),
        )
    return execute(
        db,
        "UPDATE jobs SET status='done',reason_code=%s,reason_message=%s,problem_since="
        + (problem_since() if carries_reason else 'NULL')
        + ",retry_at=NULL,retry_delay=0,wait_scope=NULL WHERE id=%s AND generation=%s AND status='running' AND kind=%s AND item=%s",
        (
            reason_code,
            reason_message,
            *((reason_code,) if carries_reason else ()),
            job.id,
            job.generation,
            job.kind,
            job.item,
        ),
    )


def retarget(db: Database, job: Job, identity: str, publication: str, targets: str) -> Cursor:
    return execute(
        db,
        """UPDATE jobs SET item=%s
            WHERE id=%s AND kind='download_media' AND item=%s AND status='done' AND generation=%s
              """
        + targets,
        (identity, job.id, job.item, job.generation, identity, publication),
    )


def save_input(db: Database, snapshot: str, identity: int, generation: int, signature: str) -> Cursor:
    return db.execute(
        "UPDATE jobs SET input_snapshot=%s::jsonb WHERE id=%s AND generation=%s AND status='running' AND input_snapshot->>'input_hash'=%s",
        (snapshot, identity, generation, signature),
    )


def block_attempt(db: Database, identity: int, generation: int) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET status='blocked' WHERE id=%s AND generation=%s AND status='pending'",
        (identity, generation),
    )


def stop(db: Database, identity: int, generation: int, *, cancelled: bool) -> Cursor:
    if cancelled:
        transition = (
            "status='cancelled',generation=generation+1,reason_code=NULL,reason_message=NULL,problem_since=NULL"
        )
    else:
        transition = "status='blocked'"
        removed = execute(
            db,
            """DELETE FROM jobs WHERE id=%s AND generation=%s AND status='running'
            AND reason_code IS NULL AND reason_message IS NULL AND wait_scope IS NULL""",
            (identity, generation),
        )
        if removed.rowcount:
            return removed
    return execute(
        db,
        f"UPDATE jobs SET {transition} WHERE id = %s AND generation = %s AND status = 'running'",
        (identity, generation),
    )


def enqueue_discovery(db: Database, feed: str, next_at: float, retry_at: float | None) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,next,retry_at,queued_wall)
            VALUES ('discover',%s,%s,%s,extract(epoch FROM clock_timestamp()))
            ON CONFLICT(kind,item) DO UPDATE SET queued_wall=excluded.queued_wall,status='pending',
                next=excluded.next,retry_at=excluded.retry_at,reason_message=NULL,reason_code=NULL,problem_since=NULL
            WHERE jobs.status='done'""",
        (feed, next_at, retry_at),
    )


def refresh_discovery(db: Database, feed: str, now: float, wall: float) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,generation,queued_wall)
           VALUES ('discover',%s,1,extract(epoch FROM clock_timestamp()))
           ON CONFLICT(kind,item) DO UPDATE SET
             queued_wall=CASE WHEN jobs.status='pending' THEN jobs.queued_wall ELSE excluded.queued_wall END,
             status='pending',reason_code=NULL,reason_message=NULL,problem_since=NULL,
             next=CASE WHEN jobs.reason_code LIKE '%%FloodWaitError' OR jobs.reason_code='youtube-admission'
                       OR (jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s) THEN jobs.next ELSE 0 END,
             retry_at=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.retry_at END,
             generation=jobs.generation+1
           WHERE jobs.status!='running'
             AND NOT (jobs.status='pending' AND jobs.reason_message IS NULL AND jobs.next<=%s)""",
        (feed, wall, wall, now),
    )


def retry_feed_fetches(db: Database, feed: str, wall: float) -> Cursor:
    return execute(
        db,
        """UPDATE jobs j SET
             queued_wall=CASE WHEN j.status='pending' THEN j.queued_wall ELSE extract(epoch FROM clock_timestamp()) END,
             status='pending',reason_code=NULL,reason_message=NULL,problem_since=NULL,
             next=CASE WHEN j.reason_code LIKE '%%FloodWaitError' OR j.reason_code='youtube-admission'
                       OR (j.wait_scope IS NOT NULL AND j.retry_at>%s) THEN j.next ELSE 0 END,
             retry_at=CASE WHEN j.wait_scope IS NOT NULL AND j.retry_at>%s THEN j.retry_at END,
             generation=j.generation+1
           FROM publications p WHERE p.feed_id=%s AND p.id=j.item AND j.kind='fetch'
             AND j.status NOT IN ('running','unavailable')
             AND (j.status!='done' OR j.reason_message IS NOT NULL OR j.reason_code IS NOT NULL)""",
        (wall, wall, feed),
    )


def rebuild(db: Database, item: str, wall: float) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,status,queued_wall) VALUES ('rebuild',%s,'pending',extract(epoch FROM clock_timestamp()))
            ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                reason_code=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,
                problem_since=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END,
                reason_message=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END,
                next=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,
                retry_at=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.retry_at ELSE NULL END""",
        (
            item,
            *([wall] * 5),
        ),
    )


def claim(db: Database, identity: int, generation: int) -> Cursor:
    return execute(
        db,
        """UPDATE jobs SET status='running',attempt=attempt+1,generation=generation+1
            WHERE id=%s AND status='pending' AND generation=%s RETURNING id,kind,item,generation""",
        (identity, generation),
    )


def retry(db: Database, status: str, next_at: float, message: str, code: str, identity: int, generation: int) -> Cursor:
    return execute(
        db,
        'UPDATE jobs SET status = %s , next = %s , reason_message = %s , reason_code = %s , problem_since = '
        + problem_since()
        + " WHERE id = %s AND generation = %s AND status = 'running'",
        (status, next_at, message, code, code, identity, generation),
    )


def interrupt_discovery(db: Database, params: tuple[str, ...], selection: str) -> Cursor:
    return execute(
        db,
        f"UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , generation = generation + 1 , next = CASE WHEN wait_scope IS NULL THEN 0 ELSE next END , retry_at = CASE WHEN wait_scope IS NULL THEN NULL ELSE retry_at END WHERE kind = 'discover' AND {selection}",
        params,
    )


def interrupt_remaining(db: Database, params: tuple[str, ...], selection: str) -> Cursor:
    return execute(
        db,
        f"UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status='pending', generation=generation+1 WHERE {selection} RETURNING kind,item",
        params,
    )


def cancel_subtitles(db: Database, feed: str, targets: str) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET status='cancelled', generation=generation+1, reason_message=NULL, reason_code=NULL, problem_since=NULL WHERE kind = 'download_media' AND status IN ( 'pending' , 'running' ) "
        + targets,
        (feed,),
    )


def resume_subtitles(db: Database, item: str, wall: float) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,status,queued_wall)
                    VALUES ('download_media',%s,'pending',extract(epoch FROM clock_timestamp()))
                    ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                      reason_code=NULL,reason_message=NULL,problem_since=NULL,
                      next=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END
                    WHERE jobs.status='cancelled'""",
        (item, wall),
    )


def unavailable(db: Database, code: str, message: str, identity: str, targets: str) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,status,reason_code,reason_message,problem_since)
            SELECT 'download_media',id,'unavailable',%s,%s,current_setting('oko.wall')::double precision """
        + targets
        + """
            ON CONFLICT(kind,item) DO UPDATE SET status='unavailable',generation=jobs.generation+1,
                reason_code=excluded.reason_code,
                reason_message=excluded.reason_message,problem_since="""
        + problem_since('excluded.reason_code'),
        (code, message, identity),
    )


def fetch_if_done(db: Database, item: str) -> Cursor:
    return execute(
        db,
        "INSERT INTO jobs ( kind , item , queued_wall ) VALUES ( 'fetch' , %s , extract(epoch FROM clock_timestamp()) ) ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.kind IN ('discover','fetch','download_media') AND jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , next = 0 , reason_code = NULL , reason_message = NULL , problem_since = NULL , generation = jobs . generation + 1 WHERE jobs . status = 'done' AND ( jobs . reason_message IS NULL OR jobs . reason_code IS NULL )",
        (item,),
    )


def retry_download(db: Database, item: str, wall: float) -> Cursor:
    return execute(
        db,
        """INSERT INTO jobs(kind,item,status,queued_wall) VALUES ('download_media',%s,'pending',extract(epoch FROM clock_timestamp()))
                ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                  queued_wall=excluded.queued_wall,
                  next=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,
                  retry_at=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.retry_at ELSE NULL END,
                  reason_code=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,
                  problem_since=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END,
                  reason_message=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END
                RETURNING id,next,retry_at,wait_scope""",
        (
            item,
            *([wall] * 5),
        ),
    )


def retry_media(db: Database, deadline: float, retry_at: float | None, identity: int) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , generation = generation + 1 , next = %s , retry_at = %s , reason_code = NULL , reason_message = NULL , problem_since = NULL WHERE id = %s",
        (deadline, retry_at, identity),
    )


def invalidate(db: Database, wall: float, ids: list[int]) -> Cursor:
    return execute(
        db,
        """UPDATE jobs SET
            status=CASE WHEN status='running' THEN 'pending' ELSE status END,generation=generation+1,
            problem_since=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN problem_since ELSE NULL END,
            reason_message=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_message ELSE NULL END,
            reason_code=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_code ELSE NULL END,
            next=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN next ELSE 0 END,
            retry_at=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN retry_at ELSE NULL END
            WHERE id=ANY(%s) RETURNING kind,item""",
        (
            *([wall] * 5),
            ids,
        ),
    )


def rebuilt_media(db: Database, item: str, code: str | None, message: str | None) -> Cursor:
    if code is None:
        return discard(db, 'download_media', [item])
    return execute(
        db,
        """INSERT INTO jobs(kind,item,status,reason_code,reason_message) VALUES ('download_media',%s,'done',%s,%s)
                    ON CONFLICT(kind,item) DO UPDATE SET status='done',generation=jobs.generation+1,
                      reason_code=excluded.reason_code,reason_message=excluded.reason_message,problem_since=NULL,next=0,retry_at=NULL""",
        (item, code, message),
    )


def preserve_revision(db: Database, revision: str, identity: str, targets: str) -> Cursor:
    return execute(
        db,
        """UPDATE jobs SET payload=jsonb_set(payload,
                    '{preserved_source_revision}',to_jsonb(%s::text)),
                    generation=generation+CASE WHEN status IN ('pending','running') THEN 1 ELSE 0 END,
                    status=CASE WHEN status IN ('pending','running') THEN 'cancelled' ELSE status END
                    WHERE item=%s AND kind IN ('filter','theses') """
        + targets,
        (revision, identity),
    )


def interrupt_job(db: Database, retry_at: float | None, deadline: float, identity: int) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET queued_wall=CASE WHEN kind IN ('discover','fetch','download_media') AND status!='pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END, status='pending', generation=generation+1, retry_at=%s, next=%s WHERE id=%s",
        (retry_at, deadline, identity),
    )


def deadline(db: Database, deadline: float, identity: int) -> Cursor:
    return execute(
        db, 'UPDATE jobs SET next = %s WHERE id = %s AND next IS DISTINCT FROM %s', (deadline, identity, deadline)
    )


def cancel_unavailable(db: Database, item: str, targets: str) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET status='cancelled',generation=generation+1,reason_code=NULL,reason_message=NULL,problem_since=NULL WHERE kind = 'download_media' AND status IN ( 'pending' , 'running' ) "
        + targets,
        (item,),
    )


def complete_media(db: Database, identity: int) -> Cursor:
    return execute(
        db,
        "DELETE FROM jobs WHERE id=%s AND status='unavailable' AND reason_code='media-metadata-changed'",
        (identity,),
    )


def enqueue_download(db: Database, item: str, now: float, wall: float) -> Cursor:
    return execute(
        db,
        "INSERT INTO jobs ( kind , item , queued_wall ) VALUES ( 'download_media' , %s , extract(epoch FROM clock_timestamp()) ) ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.kind IN ('discover','fetch','download_media') AND jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , generation = jobs . generation + 1 , reason_code = NULL , reason_message = NULL , problem_since = NULL , next = %s + greatest ( jobs . retry_delay , coalesce ( jobs . retry_at , 0 ) - %s , 0 ) , retry_at = greatest ( coalesce ( jobs . retry_at , 0 ) , %s + jobs . retry_delay ) , wait_scope = CASE WHEN jobs . retry_at > %s THEN jobs . wait_scope ELSE NULL END WHERE (jobs . status IN ( 'cancelled' , 'done' ) OR (jobs.status='unavailable' AND jobs.reason_code='media-metadata-changed'))",
        (item, now, wall, wall, wall),
    )


def reset_running(db: Database) -> Cursor:
    return execute(db, "UPDATE jobs SET status='pending', generation=generation+1 WHERE status='running'")


def reset_pending(db: Database) -> Cursor:
    return execute(db, "UPDATE jobs SET next = 0 WHERE status = 'pending' AND next IS DISTINCT FROM 0")


def save_attempt(db: Database, feed: str, data: str, job: int) -> Cursor:
    return execute(db, 'UPDATE jobs SET feed_id=%s,collection_attempt=%s::jsonb WHERE id=%s', (feed, data, job))


def clear_attempts(db: Database, feed: str) -> Cursor:
    return db.execute(
        "UPDATE jobs SET feed_id=NULL, collection_attempt=NULL WHERE status='done' AND (reason_message IS NULL OR (kind='download_media' AND reason_code='subtitles_absent')) AND feed_id=%s AND collection_attempt IS NOT NULL",
        (feed,),
    )


def defer_attempt(db: Database, identity: int, generation: int) -> Cursor:
    return execute(
        db,
        "UPDATE jobs SET status='pending',generation=generation+1 WHERE id=%s AND generation=%s AND status='running'",
        (identity, generation),
    )
