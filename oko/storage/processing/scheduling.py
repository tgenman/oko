import json
from dataclasses import dataclass
from typing import Any

from oko.collection.adapters import AdapterErrorKind, AdapterIssue
from oko.domain.collection import CollectionEffects
from oko.domain.job import Job
from oko.domain.processing import Kind, ProcessingInput
from oko.storage.database import Connection
from oko.storage.feeds.candidates import candidate
from oko.storage.feeds.collection_jobs import CollectionJobs
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import material_read, memberships, youtube_media
from oko.storage.library.media import MediaFiles
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.processing.processing_input import ProcessingInputs
from oko.storage.snapshot import saved_content
from oko.storage.transaction import lock_graph, require_transaction, rollback_on_error
from oko.storage.work import transitions
from oko.storage.work.job_repository import CollectionApplicationState, JobRejected, JobRepository


@dataclass(eq=False)
class Scheduling:
    db: Connection
    inputs: ProcessingInputs
    queue: JobRepository
    processing: ProcessingState
    collection_jobs: CollectionJobs

    def finish(self, job: Job, *, reason_code: str | None = None, reason_message: str | None = None) -> None:
        with rollback_on_error(self.db):
            if job.kind != 'discover':
                lock_graph(self.db)
            carries_reason = reason_message is not None and reason_code is not None and job.kind == 'fetch'
            changed = transitions.finish(self.db, job, reason_code, reason_message, carries_reason)
            if not changed.rowcount:
                raise JobRejected('Attempt no longer owns this job')
            if job.kind == 'filter':
                self.processing.filter_changed(job.item)
            self.queue.complete_collection_outcome(job)

    def save_input(self, job: Job, work: ProcessingInput) -> None:
        selected = self.inputs.live_settings(job.item)
        snapshot = dict(
            input_hash=work.input_hash,
            generation=job.generation,
            feed_id=selected['feed_id'],
            rules=selected['values'],
            public_ai=work.public_ai,
            public_processor=work.public_processor,
            no_input=work.no_input,
            sources=[dict(id=source.id, version=source.version) for source in work.request.sources],
        )
        changed = transitions.save_input(
            self.db, json.dumps(snapshot, ensure_ascii=False), job.id, job.generation, work.input_hash
        ).rowcount
        if changed != 1:
            raise JobRejected('Attempt no longer owns this input')

    def claim_processing(self, kind: Kind, now: float) -> Job | None:
        # The common claim code retains monotonic generations and interrupted choices.
        return self.next_job(now, ai_only=True, processing_kind=kind)

    def fail(self, job: Job, error: str, *, code: str) -> None:
        require_transaction(self.db)
        valid = self.queue.valid(job)
        self.collection_jobs.fail(job, AdapterIssue(code, error, AdapterErrorKind.temporary))
        if valid and job.kind == 'filter':
            self.processing.filter_changed(job.item)
        if not self.inputs.stage_enabled(job.item, job.kind):
            transitions.block_attempt(self.db, job.id, job.generation)
            self.processing.results.status(job.item)

    def cancel(self, job: Job) -> None:
        self._stop_running(job, cancelled=True)

    def block(self, job: Job) -> None:
        self._stop_running(job, cancelled=False)

    def _stop_running(self, job: Job, *, cancelled: bool) -> None:
        if (cancelled and job.kind != 'discover') or (
            not cancelled and job.kind in ('fetch', 'download_media', 'filter', 'theses')
        ):
            lock_graph(self.db)
        transition = (
            "status = 'cancelled', generation = generation + 1, reason_code=NULL, reason_message=NULL, problem_since=NULL"
            if cancelled
            else "status = 'blocked'"
        )
        changed = transitions.stop(self.db, job.id, job.generation, transition).rowcount
        if changed and job.kind == 'filter':
            self.processing.filter_changed(job.item)

    def refresh_discovery(self, feed: str) -> None:
        require_transaction(self.db)
        discovery = feed
        active = self.db.execute(
            "SELECT 1 FROM jobs WHERE kind = 'discover' AND item = %s AND ( status = 'running' OR ( status = 'pending' AND reason_message IS NULL AND next <= %s ) )",
            (discovery, self.queue.clock()),
        ).fetchone()
        if not active:
            self.collection_jobs.enqueue_discovery(feed)
            transitions.refresh_discovery(self.db, self.queue.wall_clock(), self.queue.wall_clock(), discovery)

    def retry_feed_fetches(self, feed: str) -> None:
        require_transaction(self.db)
        for row in self.db.execute(
            "SELECT i.id,j.reason_message,j.reason_code,j.status FROM publications i JOIN jobs j ON j . item = i . id AND j . kind = 'fetch' WHERE i.feed_id = %s AND j . status != 'running'",
            (feed,),
        ).fetchall():
            if (
                row['status'] == 'unavailable'
                or row['status'] == 'done'
                and row['reason_message'] is None
                and row['reason_code'] is None
            ):
                continue
            transitions.retry_fetch(self.db, self.queue.wall_clock(), self.queue.wall_clock(), row['id'])

    def retry_feed_processing(self, feed: str) -> None:
        require_transaction(self.db)
        for kind in ('filter', 'theses'):
            for row in self.db.execute(
                'SELECT j.item FROM jobs j JOIN publications p ON p.id=j.item WHERE p.feed_id=%s AND j.kind=%s AND j.reason_message IS NOT NULL',
                (feed, kind),
            ).fetchall():
                self.processing.retry_processing(row[0], kind)

    def retry_material(self, item: str) -> bool:
        require_transaction(self.db)
        if not memberships.exists(self.db, item):
            return False
        self.retry_linked(item)
        self.retry_media(item, revalidate_ready=False)
        if self.db.execute(
            "SELECT 1 FROM publications WHERE id=%s AND status='pending_collection'", (item,)
        ).fetchone():
            self.queue.enqueue_fetch(item)
            transitions.manual_fetch(self.db, item)
        return True

    def next_job(self, now: float, source_feed: str = '', **options: Any) -> Job | None:
        require_transaction(self.db)
        job = self.queue.claim(candidate(self.db, now, source_feed, **options))
        if job and job.kind == 'filter':
            self.processing.filter_changed(job.item)
        return job

    def has_due_job(self, now: float, **options: Any) -> bool:
        return candidate(self.db, now, **options) is not None

    def retry(
        self,
        job: Job,
        now: float,
        error: str,
        delay: float = 1,
        *,
        code: str | None = None,
        terminal: bool = False,
        issue: AdapterIssue | None = None,
    ) -> None:
        require_transaction(self.db)
        with rollback_on_error(self.db):
            if job.kind in ('discover', 'fetch', 'rebuild', 'filter', 'theses'):
                valid = self.queue.valid(job)
                self.collection_jobs.fail(
                    job,
                    issue
                    or AdapterIssue(
                        code or 'collection-failed',
                        error,
                        AdapterErrorKind.permanent if terminal else AdapterErrorKind.temporary,
                    ),
                )
                if valid and job.kind == 'filter':
                    self.processing.filter_changed(job.item)
                if valid and not self.queue.valid(job):
                    self.queue.complete_collection_outcome(job)
                return
            lock_graph(self.db)
            transitions.retry(
                self.db,
                'failed' if terminal else 'pending',
                0 if code == 'ai-permission' else now + delay,
                error,
                code or job.kind,
                job.id,
                job.generation,
            )

    def interrupted(self, feeds: set[str] | None = None) -> None:
        require_transaction(self.db)
        selection = "status='running'"
        params: tuple[str, ...] = ()
        if feeds is not None:
            placeholders = ','.join('%s' for _ in feeds) or "''"
            owner_query = f'SELECT id FROM publications WHERE feed_id IN ({placeholders})'
            selection += f' AND (item IN ({placeholders}) OR item IN ({owner_query}) OR item IN (SELECT m.id FROM media_files m JOIN ({owner_query}) owner ON owner.id=m.publication_id))'
            params = (*feeds, *feeds, *feeds)

        lock_graph(self.db)
        # A configuration cancellation is not a failed discovery request.
        transitions.interrupt_discovery(self.db, params, selection)
        self.collection_jobs.interrupt(feeds, backoff=False)
        changed = transitions.interrupt_remaining(self.db, params, selection).fetchall()
        for row in changed:
            if row['kind'] == 'filter':
                self.processing.filter_changed(row['item'])

    def prepare_youtube(self, feed: str, want_captions: bool) -> None:
        require_transaction(self.db)
        if not want_captions:
            lock_graph(self.db)
            transitions.cancel_subtitles(
                self.db,
                feed,
                "AND item IN ( SELECT m.id FROM media_files m JOIN (SELECT id FROM publications WHERE feed_id=%s) owner ON owner.id=m.publication_id WHERE m.resource_key = 'youtube:subtitles' )",
            )
            return
        # This runs in the reader loop. Admission needs only the saved caption
        # state, not a reader material with filters, theses and provenance.
        rows = self.db.execute(
            "SELECT items.id , items.platform , items.content FROM publications items WHERE items.feed_id = %s AND items.content ? 'blocks' AND NOT EXISTS ( SELECT 1 FROM jobs WHERE kind = 'fetch' AND item = items . id AND status IN ( 'pending' , 'running' ) )",
            (feed,),
        ).fetchall()
        for row in rows:
            content = saved_content(row['content'], mutable=True)
            subtitles = youtube_media.subtitle_id(content)
            if subtitles is None:
                continue
            if youtube_media.subtitle_state(self.collection_jobs.media, content, row['id']) == 'not_requested':
                transitions.resume_subtitles(self.db, subtitles, self.queue.wall_clock())
                self.processing.reconcile_accepted_item(row['id'])

    def schedule_collection_effects(self, effects: CollectionEffects, state: CollectionApplicationState) -> None:
        self.queue.check_collection_effects(effects, state)
        db = self.db
        for item in effects.invalidated_fetch:
            running = db.execute(
                "SELECT id,generation FROM jobs WHERE kind='fetch' AND item=%s AND status='running'", (item,)
            ).fetchone()
            if running:
                self.cancel(Job(running['id'], 'fetch', item, running['generation']))
                if item in effects.fetch:
                    effects.fetch[item] = True
        for item, changed in effects.fetch.items():
            if changed:
                self.queue.enqueue_fetch(item)
            else:
                transitions.fetch_if_done(db, item)
        for item in effects.media:
            self.collection_jobs.schedule_media(item)

    def retry_media(self, item: str, *, revalidate_ready: bool = True) -> None:
        if self.collection_jobs.retry_downloads(item, revalidate_ready=revalidate_ready):
            self.processing.reconcile_accepted_item(item)

    def retry_linked(self, item: str) -> None:
        for row in self.db.execute(
            'SELECT p.id,p.status FROM publication_links l JOIN publications p ON p.id=l.target_publication_id WHERE l.source_publication_id=%s',
            (item,),
        ).fetchall():
            if row['status'] == 'pending_collection':
                self.queue.enqueue_fetch(row['id'])
                transitions.manual_fetch(self.db, row['id'])
            self.retry_media(row['id'], revalidate_ready=False)

    def invalidate_processing(self, feeds: set[str] | None = None) -> None:
        """Revoke stale active attempts using current facts and Job generations."""
        lock_graph(self.db)
        rows = self.db.execute(
            """SELECT j.id,j.item,j.payload
            FROM jobs j JOIN publications p ON p.id=j.item
            WHERE j.kind IN ('filter','theses')
            AND (j.status IN ('pending','running','blocked','failed','unavailable') OR j.reason_code='processor-config')
            AND (%s::text[] IS NULL OR p.feed_id=ANY(%s::text[]) OR EXISTS (
                SELECT 1 FROM publication_links l JOIN publications target ON target.id=l.target_publication_id
                WHERE l.source_publication_id=p.id AND target.feed_id=ANY(%s::text[])))""",
            (list(feeds) if feeds is not None else None,) * 3,
        ).fetchall()
        stale = []
        for start in range(0, len(rows), 400):
            batch = rows[start : start + 400]
            identities = {row['item'] for row in batch if row['item']}
            revisions = {}
            if identities:
                with material_read.material_inputs(self.db, identities):
                    revisions = {identity: self.inputs.revision(identity) for identity in identities}
            for row in batch:
                current = revisions.get(row['item'])
                if (
                    row['payload'].get('input_revision') != current
                    and row['payload'].get('preserved_source_revision') != current
                ):
                    stale.append(row)
        if not stale:
            return
        ids = [row['id'] for row in stale]
        changed = transitions.invalidate(self.db, self.queue.wall_clock(), ids).fetchall()
        for row in changed:
            if row['kind'] == 'filter':
                self.processing.filter_changed(row['item'])

    def apply_collection(self, effects: CollectionEffects, *, job: Job) -> None:
        try:
            state = self.queue.begin_collection_effects(effects, job)
            for identity, (code, message) in effects.unavailable_media.items():
                self.collection_jobs.mark_media_unavailable(identity, code, message)
            for item in effects.source_url_changes:
                self.processing.invalidate_source_metadata_inputs(item)
            for item, preserve in effects.source_title_changes.items():
                self.processing.invalidate_source_metadata_inputs(item, title=True, preserve_cancelled=preserve)
            for item, preserve in effects.parent_notifications.items():
                self.processing.notify_parents(item, preserve_cancelled=preserve)
            self.schedule_collection_effects(effects, state)
            for item in sorted(effects.processing_items):
                self.processing.reconcile_accepted_item(item)
            if effects.sync_processing:
                self.processing.sync()
            for item in sorted(effects.refresh_status):
                self.processing.results.status(item)
            self.queue.complete_collection_effects(effects, state)
        except BaseException:
            self.queue.reject_collection_effects()
            raise


def refresh_feed(media: MediaFiles, subscriptions: SubscriptionRepository, jobs: Scheduling, feed: str) -> None:
    for publication in media.publications_for_feed(feed):
        jobs.retry_media(publication, revalidate_ready=False)
    subscriptions.resume_history(feed)
    jobs.refresh_discovery(feed)
    jobs.retry_feed_fetches(feed)
    jobs.retry_feed_processing(feed)
