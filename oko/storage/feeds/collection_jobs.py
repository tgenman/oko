"""Durable retry policy shared by publication fetch and individual file jobs.

Mutations participate in the caller's transaction; no external work happens here.
"""

from dataclasses import dataclass

from oko.collection.adapters import AdapterErrorKind, AdapterIssue
from oko.domain.job import Job
from oko.storage.database import Connection
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import records
from oko.storage.library.media import MediaFiles
from oko.storage.media_paths import existing_file
from oko.storage.transaction import lock_graph, require_transaction, require_write, transaction
from oko.storage.work import transitions
from oko.storage.work.job_repository import JobRejected, JobRepository

_TARGET = "kind IN ('discover','fetch','rebuild','filter','theses','download_media')"


@dataclass(eq=False)
class CollectionJobs:
    db: Connection
    queue: JobRepository
    subscriptions: SubscriptionRepository
    media: MediaFiles

    def interrupt(self, feeds: set[str] | None = None, *, backoff: bool = True) -> None:
        lock_graph(self.db)
        initial = self.subscriptions.retry_settings()['initial_seconds']
        for row in self.db.execute(f"SELECT * FROM jobs WHERE status = 'running' AND {_TARGET}").fetchall():
            owner = self.media.owner(row['item']) if row['kind'] == 'download_media' else row['item']
            feed = self.db.execute(
                'SELECT i.feed_id AS feed_id FROM publications i WHERE i.id = %s', (owner,)
            ).fetchone()
            if feeds is not None and (
                row['item'] not in feeds if row['kind'] == 'discover' else feed is None or feed[0] not in feeds
            ):
                continue
            until = (
                max(row['retry_at'] or 0, self.queue.wall_clock() + max(initial, row['retry_delay']))
                if backoff
                else row['retry_at']
                if row['wait_scope']
                else None
            )
            transitions.interrupt_job(
                self.db, until, self.queue.clock() + max(0, until - self.queue.wall_clock()) if until else 0, row['id']
            )

    def recover(self) -> None:
        require_transaction(self.db)
        self.interrupt()
        for row in self.db.execute(f"SELECT id , retry_at FROM jobs WHERE status = 'pending' AND {_TARGET}").fetchall():
            deadline = self.queue.clock() + max(0, row['retry_at'] - self.queue.wall_clock()) if row['retry_at'] else 0
            transitions.deadline(self.db, deadline, row['id'])

    def fail(self, job: 'Job', issue: AdapterIssue, *, cancelled: bool = False) -> None:
        if job.kind != 'discover':
            lock_graph(self.db)
        if not self.queue.valid(job):
            return
        self.queue.fail(job, issue, self.subscriptions.retry_settings(), cancelled=cancelled)

    def schedule_media(self, item: str) -> None:
        lock_graph(self.db)
        db = self.db
        transitions.cancel_unavailable(
            db, item, "AND item IN ( SELECT id FROM media_files WHERE publication_id = %s AND status = 'unavailable' )"
        )
        for row in db.execute(
            "SELECT j.id,j.item FROM jobs j JOIN media_files m ON m.id=j.item WHERE j.kind='download_media' AND j.status='unavailable' AND j.reason_code='media-metadata-changed' AND m.publication_id=%s AND m.status='ready'",
            (item,),
        ).fetchall():
            if self.media.file(item, row['item']) is None:
                continue
            transitions.complete_media(db, row['id'])
        owner = db.execute('SELECT feed_id FROM publications WHERE id=%s', (item,)).fetchone()
        captions_allowed = bool(owner and owner['feed_id'] and self.subscriptions.youtube_theses(owner['feed_id']))
        for row in db.execute(
            "SELECT id,resource_key FROM media_files WHERE publication_id=%s AND status='pending_download'",
            (item,),
        ).fetchall():
            if row['resource_key'] == 'youtube:subtitles' and not captions_allowed:
                continue
            now, wall = self.queue.clock(), self.queue.wall_clock()
            transitions.enqueue_download(db, row['id'], now, wall)

    def restart(self) -> None:
        with self.db:
            self.interrupt()
            transitions.reset_running(self.db)
            transitions.reset_pending(self.db)
        with transaction(self.db):
            self.recover()

    def retired_media_jobs(self) -> list[tuple[Job, str | None]]:
        rows = self.db.execute("""SELECT j.id,j.item,j.generation,j.payload->>'retired_media_key' AS storage_key
            FROM jobs j WHERE j.kind='download_media' AND j.status<>'running' AND j.payload ? 'retired_media_key'
              AND NOT EXISTS (SELECT 1 FROM media_files m WHERE m.id=j.item)""").fetchall()
        return [(Job(row['id'], 'download_media', row['item'], row['generation']), row['storage_key']) for row in rows]

    def finish_retired_media_cleanup(self, job: Job, key: str | None) -> None:
        require_transaction(self.db)
        transitions.remove_retired(self.db, job, key, 'AND NOT EXISTS (SELECT 1 FROM media_files m WHERE m.id=j.item)')

    def retarget_completed_media(self, job: Job, identity: str, publication: str) -> None:
        """Keep the accepted file and its completed Job together in one transaction."""
        require_write(self.db)
        changed = transitions.retarget(
            self.db,
            job,
            identity,
            publication,
            'AND EXISTS (SELECT 1 FROM media_files WHERE id=%s AND publication_id=%s)',
        )
        if not changed.rowcount:
            self.db.transaction_failed = True
            raise JobRejected('Completed Job no longer owns its replacement media')

    def enqueue_discovery(self, feed: str, next_at: float = 0) -> None:
        require_transaction(self.db)
        if self.db.execute('SELECT 1 FROM feeds WHERE id=%s AND deleted', (feed,)).fetchone():
            return
        # Monotonic deadlines belong to this process; persist their wall-clock
        # equivalent so a continuation keeps its remaining delay after restart.
        retry_at = self.queue.wall_clock() + max(0, next_at - self.queue.clock()) if next_at else None
        transitions.enqueue_discovery(self.db, feed, next_at, retry_at)

    def enqueue_rebuild(self, item: str) -> bool:
        lock_graph(self.db)
        row = self.db.execute('SELECT id FROM publications WHERE id=%s AND feed_id IS NOT NULL', (item,)).fetchone()
        if row is None:
            return False
        transitions.rebuild(self.db, item, self.queue.wall_clock())
        return True

    def mark_media_unavailable(self, identity: str, code: str, message: str) -> None:
        """Record a durable media failure inside the collection transaction."""
        require_write(self.db)
        db = self.db
        changed = transitions.unavailable(db, code, message, identity, 'FROM media_files WHERE id=%s')
        if not changed.rowcount:
            raise JobRejected('Media target no longer exists')

    def fail_media(self, job: Job, issue: AdapterIssue) -> None:
        if issue.kind == AdapterErrorKind.media_changed:
            issue = AdapterIssue(
                'media-metadata-changed',
                issue.message,
                AdapterErrorKind.unavailable,
                issue.publication,
                issue.media_key,
            )
        self.fail(job, issue)

    def change_adapter(self, feed: str) -> None:
        db = self.db
        lock_graph(db)
        transitions.cancel_downloads(
            db,
            feed,
            'AND item IN ( SELECT m.id FROM media_files m JOIN (SELECT id FROM publications WHERE feed_id=%s) owner ON owner.id=m.publication_id )',
        )
        transitions.fetch_all(
            db,
            feed,
            "SELECT 'fetch' , items.id , extract(epoch FROM clock_timestamp()) FROM publications items WHERE items.feed_id = %s",
        )
        self.enqueue_discovery(feed)

    def retry_downloads(self, item: str, *, revalidate_ready: bool) -> bool:
        """Manual retry preserves source deadlines and the accumulated backoff."""
        lock_graph(self.db)
        owner = self.db.execute('SELECT platform,feed_id FROM publications WHERE id=%s', (item,)).fetchone()
        captions_allowed = (
            not owner or owner['platform'] != 'youtube' or self.subscriptions.youtube_theses(owner['feed_id'])
        )

        for file in self.media.publication_rows(item):
            if file['status'] != 'ready' or existing_file(self.media.root, file['storage_key']) is not None:
                continue
            records.lost_file(self.db, file['id'])
            transitions.retry_download(self.db, file['id'], self.queue.wall_clock())
        rows = self.db.execute(
            """SELECT j.id,j.item,j.next,j.retry_at,j.wait_scope,m.resource_key,m.status AS media_status
                FROM jobs j JOIN media_files m ON m.id=j.item
                WHERE m.publication_id=%s AND j.kind='download_media'
                  AND (j.status IN ('failed','unavailable','pending') OR j.status='done' AND m.status='unavailable')""",
            (item,),
        ).fetchall()
        for row in rows:
            if (
                row['media_status'] == 'ready'
                and not revalidate_ready
                or row['resource_key'] == 'youtube:subtitles'
                and not captions_allowed
            ):
                continue
            waiting = bool(row['wait_scope'] and row['retry_at'] and row['retry_at'] > self.queue.wall_clock())
            transitions.retry_media(
                self.db, row['next'] if waiting else 0, row['retry_at'] if waiting else None, row['id']
            )
            records.redownload(self.db, row['item'])
        return bool(rows)
