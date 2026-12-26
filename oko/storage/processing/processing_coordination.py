"""Current processing work and reconciliation of dependent reader results."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from oko.domain.processing import Kind
from oko.storage.database import Connection
from oko.storage.feeds.collection_jobs import CollectionJobs
from oko.storage.library import records, youtube_media
from oko.storage.library.media import MediaFiles
from oko.storage.library.publication_document import stored_content
from oko.storage.media_paths import existing_file
from oko.storage.processing import processing_batch
from oko.storage.processing.processing_state import ProcessingRepository
from oko.storage.snapshot import reading_snapshot, saved_content
from oko.storage.transaction import begin_write, lock_graph, require_transaction
from oko.storage.work import transitions

# The host serves readers between steps: a batch must stay as short as one write step.
RECOVERY_BATCH = 50


@dataclass(eq=False)
class ProcessingState:
    db: Connection
    results: ProcessingRepository
    collection_jobs: CollectionJobs
    media: MediaFiles
    recovering: bool = False
    background: bool = False

    def recovery_steps(self, *, seed: bool = True) -> Iterator[None]:
        """Commit one bounded step at a time; callers may yield only between steps."""
        self.recovering = True
        if seed:
            # Startup recovery walks the existing library in bounded transactions;
            # it does not materialize another persistent queue for every item.
            # A normal restart changes almost nothing, so one read confirms a
            # batch and only publications with a pending change get their own step.

            after: str | None = None
            while True:
                query = (
                    'SELECT id FROM publications WHERE TRUE'
                    + (' AND id>%s' if after is not None else '')
                    + ' ORDER BY id LIMIT %s'
                )
                batch = [
                    row[0]
                    for row in self.db.execute(
                        query, (after, RECOVERY_BATCH) if after is not None else (RECOVERY_BATCH,)
                    )
                ]
                if not batch:
                    break
                after = batch[-1]
                begin_write(self.db)
                changed = processing_batch.confirm_settled(self.results, batch)
                yield
                for item in changed:
                    self.reconcile_item(item)
                    yield
        while self.media.repairs:
            self._repair_one()
            yield

    def invalidate(self, scope: str = 'oko', owner: str = 'global') -> None:
        query = 'SELECT DISTINCT i . id FROM publications i JOIN (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m ON m.id = i . id JOIN feeds f ON f . id = m . feed_id WHERE NOT i.viewed'
        params: tuple[str, ...] = ()
        if scope in ('feed', 'folder'):
            condition = 'f.id=%s' if scope == 'feed' else 'f.folder_id=%s'
            query += ' AND ' + condition
            # A linked source's privacy participates in its parent's AI input.
            query += (
                """ UNION SELECT DISTINCT parent.id FROM publications parent
                JOIN publication_links l ON l.source_publication_id=parent.id
                JOIN (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m ON m.id=l.target_publication_id
                JOIN feeds f ON f.id=m.feed_id WHERE NOT parent.viewed AND """
                + condition
            )
            params = (owner, owner)
        items = [row[0] for row in self.db.execute(query, params).fetchall()]

        processing_batch.reconcile_settings(self.results, items)

    def filter_changed(self, item: str) -> None:
        """Update the dependent stage in the same transaction as the filter Job."""

        self._stage(item, 'theses')
        self.results.status(item)

    def pending(self) -> bool:
        return bool(self.media.repairs)

    def sync(self) -> None:
        """Reconcile persisted affected publications in dependency order."""
        if self.recovering or self.background:
            return
        while self.media.repairs:
            self._repair_one()

    def _repair_one(self) -> None:
        require_transaction(self.db)
        item = min(self.media.repairs)
        self.media.repairs.remove(item)
        self.media.repairing.add(item)
        try:
            begin_write(self.db)
            self.db.after_rollback(lambda: self.media.repairs.add(item))
            lock_graph(self.db)
            row = self.db.execute('SELECT content FROM publications WHERE id=%s', (item,)).fetchone()
            content = saved_content(row[0], mutable=True) if row else {}
            identity = youtube_media.subtitle_id(content)
            media = (
                self.db.execute(
                    "SELECT storage_key FROM media_files WHERE id=%s AND publication_id=%s AND status='ready'",
                    (identity, item),
                ).fetchone()
                if identity
                else None
            )
            if media and (not media[0] or existing_file(self.media.root, media[0]) is None):
                records.missing(self.db, identity)
                records.content(self.db, json.dumps(stored_content(content), ensure_ascii=False), item)
                transitions.recover_download(self.db, identity)
                self.collection_jobs.schedule_media(item)
                self.notify_parents(item)
            self.reconcile_accepted_item(item)
        except BaseException:
            self.media.repairs.add(item)
            raise
        finally:
            self.media.repairing.discard(item)

    def reconcile_item(self, item: str) -> None:
        require_transaction(self.db)
        # Accepted state and both stage Jobs commit together.
        begin_write(self.db)
        self.reconcile_accepted_item(item)

    def reconcile_accepted_item(self, item: str, *, preserve_cancelled: bool = False) -> None:
        """Update both processing Jobs inside the owner's acceptance transaction."""

        if not self.db.in_transaction:
            raise RuntimeError('Accepted publication requires an owned transaction')
        self.results.reconcile(item)
        row = self.db.execute('SELECT viewed FROM publications WHERE id=%s', (item,)).fetchone()
        if row and row['viewed']:
            return
        for kind in ('filter', 'theses'):
            self._stage(item, kind, preserve_cancelled=preserve_cancelled)
        self.results.status(item)

    def _stage(self, item: str, kind: Kind, *, preserve_cancelled: bool = False) -> None:
        with reading_snapshot():
            candidates = [
                (identity, signature, self.results.satisfied(identity, kind), self.results.revision(identity))
                for identity, signature in self.results.candidates(kind, item=item)
            ]
        self.reconcile(kind, candidates, preserve_cancelled=preserve_cancelled)

    def reconcile(
        self, kind: Kind, candidates: list[tuple[str, str | None, bool, str]], *, preserve_cancelled: bool = False
    ) -> None:
        lock_graph(self.db)
        db = self.db
        for item, input_hash, satisfied, revision in candidates:
            job = db.execute(
                "SELECT status,payload,input_snapshot->>'input_hash' AS input_hash FROM jobs WHERE kind=%s AND item=%s",
                (kind, item),
            ).fetchone()
            transition = self.results.transition(
                kind, item, job, input_hash, satisfied, revision, preserve_cancelled=preserve_cancelled
            )
            if transition is None:
                continue

            if transition == 'revision':
                transitions.revision(db, revision, kind, item)
                continue
            if job and transition in ('unblock', 'block'):
                if transition == 'unblock':
                    transitions.unblock(db, kind, item)
                else:
                    transitions.block(db, kind, item)
                if kind == 'filter':
                    self.filter_changed(item)
                self.results.status(item)
                continue
            if transition == 'cancel':
                transitions.cancel(db, kind, item)
            else:
                wall = self.results.wall_clock()
                transitions.replace_stage(
                    db,
                    kind,
                    item,
                    transition,
                    json.dumps(dict(input_revision=revision)),
                    json.dumps(dict(input_hash=input_hash)),
                    wall,
                )
            if kind == 'filter' and job:
                self.filter_changed(item)

    def invalidate_source_metadata_inputs(
        self, item: str, *, title: bool = False, preserve_cancelled: bool = False
    ) -> None:
        """Retain results but invalidate work involving changed source metadata."""
        lock_graph(self.db)
        target_query = """SELECT p.id,p.processing_metadata FROM publication_links l
            JOIN publications p ON p.id=l.source_publication_id WHERE l.target_publication_id=%s"""
        params: tuple[str, ...] = (item,)
        if not title:
            target_query = 'SELECT id,processing_metadata FROM publications WHERE id=%s UNION ' + target_query
            params = (item, item)
        stale_key = 'source_title_stale' if title else 'source_url_stale'
        for targets in self.db.row_pages(target_query, params):
            ids = [row['id'] for row in targets]
            rows = self.db.execute(
                """SELECT id,kind,item,generation,status,input_snapshot,payload
                FROM jobs WHERE kind IN ('filter','theses') AND item=ANY(%s)""",
                (ids,),
            ).fetchall()

            def affected(row: Any) -> bool:
                if row is None or row['item'] == item:
                    return True
                snapshot = row['input_snapshot']
                sources = snapshot.get('sources') if isinstance(snapshot, dict) else None
                return (
                    not isinstance(sources, list)
                    or any(not isinstance(source, dict) or not isinstance(source.get('id'), str) for source in sources)
                    or any(source['id'] == item for source in sources)
                )

            saved_targets: set[tuple[str, str]] = set()
            metadata_updates: list[tuple[str, str]] = []
            for target in targets:
                metadata = json.loads(target['processing_metadata'])
                updated = False
                for kind, key in (('filter', 'filter'), ('theses', 'summary')):
                    saved = metadata.get(key)
                    if isinstance(saved, dict) and saved.get('reason') != 'no_input':
                        saved_targets.add((target['id'], kind))
                        if not saved.get(stale_key):
                            saved[stale_key] = True
                            updated = True
                if updated:
                    metadata_updates.append((target['id'], json.dumps(metadata, ensure_ascii=False)))
            if metadata_updates:
                records.metadata_batch(
                    self.db, [row[0] for row in metadata_updates], [row[1] for row in metadata_updates]
                )
            for row in rows:
                if row['status'] == 'cancelled':
                    continue
                if row['status'] == 'running':
                    if affected(row):
                        self.collection_jobs.queue.revoke_running_input(row)
                elif affected(row) or (row['item'], row['kind']) in saved_targets:
                    transitions.clear_input(self.db, row['id'])
            if title:
                processing_batch.reconcile_settings(self.results, ids, preserve_cancelled=preserve_cancelled)
            else:
                for target in targets:
                    self.reconcile_accepted_item(target['id'])

    def revoke_changed_running_inputs(self) -> None:
        """Revoke attempts only when their public AI permission is withdrawn."""
        lock_graph(self.db)
        rows = self.db.execute("""SELECT id,kind,item,generation,input_snapshot
            FROM jobs WHERE status='running' AND kind IN ('filter','theses')""").fetchall()
        for row in rows:
            snapshot = row['input_snapshot'] or {}
            if (
                snapshot.get('public_ai')
                and snapshot.get('public_processor', True)
                and not self.results.inputs.live_settings(row['item'])['public_ai']
            ):
                self.collection_jobs.queue.revoke_running_input(row)

    def retry_processing(self, item: str, kind: Kind) -> bool:
        db = self.db
        lock_graph(db)
        if not db.execute('SELECT 1 FROM jobs WHERE kind=%s AND item=%s', (kind, item)).fetchone():
            return False
        current_input = self.results.inputs.input_hash(item, kind)
        if current_input is None:
            return False
        self.collection_jobs.queue.forget_execution(kind, item)
        transitions.retry_stage(db, current_input, kind, item)
        if kind == 'filter':
            self.filter_changed(item)
        return True

    def backfill_processing_steps(self) -> Iterator[None]:
        require_transaction(self.db)
        for kind in ('filter', 'theses'):
            # The partial index excludes unrelated completed work.
            identities = [
                row[0]
                for row in self.db.execute(
                    "SELECT id FROM jobs WHERE kind=%s AND input_snapshot IS NOT NULL AND (payload::jsonb->>'input_revision') IS NULL",
                    (kind,),
                )
            ]
            for identity in identities:
                require_transaction(self.db)
                row = self.db.execute(
                    "SELECT id,item,input_snapshot->>'input_hash' AS input_hash FROM jobs WHERE id=%s AND kind=%s AND input_snapshot IS NOT NULL AND (payload::jsonb->>'input_revision') IS NULL",
                    (identity, kind),
                ).fetchone()
                if row is not None and row['input_hash'] == self.results.inputs.input_hash(row['item'], kind):
                    revision = self.results.inputs.revision(row['item'])
                    transitions.backfill(self.db, revision, row['id'])
                yield

    def notify_parents(self, item: str, *, preserve_cancelled: bool = False) -> None:
        lock_graph(self.db)
        rows = self.db.execute(
            'SELECT DISTINCT source_publication_id FROM publication_links WHERE target_publication_id = ANY(%s)',
            ([item],),
        ).fetchall()
        for row in rows:
            self.reconcile_accepted_item(row[0], preserve_cancelled=preserve_cancelled)
