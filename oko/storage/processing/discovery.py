"""Persistence of a discovered publication page in the caller's transaction."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from oko.collection.adapters import PublicationContent
from oko.collection.telegram.contracts import HistoryEnvelope
from oko.domain.collection import CollectionEffects
from oko.storage.database import Connection, expect_row
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import memberships as membership_graph
from oko.storage.library import records
from oko.storage.library.reader_versions import ReaderVersions
from oko.storage.processing.publications import Publications
from oko.storage.processing.reading_mutations import ReadingMutations
from oko.storage.reader_status import changed as status_changed
from oko.storage.transaction import lock_graph, require_write, rollback_on_error
from oko.storage.work.collection_diagnostics import CollectionDiagnostics
from oko.storage.work.job_repository import JobRepository


@dataclass(eq=False)
class DiscoveryRepository:
    db: Connection
    publications: Publications
    subscriptions: SubscriptionRepository
    versions: ReaderVersions
    effects: JobRepository
    mutations: ReadingMutations
    clock: Callable[[], float]
    fault: Callable[[str], None]

    def accept(
        self,
        publications: Sequence[PublicationContent],
        cursor: str,
        feed: str,
        namespace: str = '',
        *,
        description: str | None = None,
        successful: bool = True,
    ) -> CollectionEffects:
        with rollback_on_error(self.db):
            require_write(self.db)
            effects = CollectionDiagnostics()
            lock_graph(self.db)
            history_items = []
            item_status_changed = False
            saved_items: set[str] = set()
            added_memberships: list[str] = []
            completed_links: set[str] = set()
            envelope = HistoryEnvelope.decode(cursor, adapter='web') if namespace == 'telegram-web' else None
            history_row = self.db.execute(
                'SELECT run,restore_unread FROM initial_history WHERE feed=%s', (feed,)
            ).fetchone()
            selection = json.loads(cursor) if not envelope and history_row else {}
            result_run = envelope.position.get('run', 'initial') if envelope else selection.get('run')
            stale_history = bool(history_row and result_run and result_run != history_row['run'])
            enrolled = set(envelope.selection.enrolled_ids) if envelope else set(selection.get('history_enroll', []))
            if stale_history:
                enrolled.clear()
            for publication in publications:
                ref = publication.metadata.reference
                identity = ref.key.external_id
                url = ref.url
                members = tuple(publication.content.get('extra', {}).get('telegram', {}).get('members', ()))
                published = publication.metadata.published_at.timestamp() if publication.metadata.published_at else None
                needs_fetch = publication.needs_fetch
                # Earlier entries can create linked identities in this page.
                plan = self.publications.preparation.plan(feed, publication)
                item = plan.item
                initial = (
                    {'extra': {'telegram': {'members': list(members)}}} if ref.key.platform.value == 'telegram' else {}
                )
                inserted = bool(
                    records.discover(
                        self.db,
                        item,
                        url,
                        json.dumps(initial),
                        ref.key.platform.value,
                        ref.key.external_id,
                        published,
                        self.clock(),
                    ).rowcount
                )
                item_status_changed |= inserted
                membership = membership_graph.add(self.db, feed, item, newly_created=inserted)
                if membership:
                    added_memberships.append(item)
                    saved_items.add(item)
                self.publications.identify(item, ref, effects=effects)
                if plan.content is not None:
                    previous = expect_row(
                        self.db.execute('SELECT content FROM publications WHERE id=%s', (item,)).fetchone()
                    )
                    completed = 'blocks' not in previous['content']
                    self.publications.publish(item, plan.content, effects)
                    effects.invalidated_fetch.add(item)
                    if needs_fetch:
                        records.pending(self.db, item)
                    if completed:
                        completed_links.add(item)
                    saved_items.add(item)
                row = expect_row(
                    self.db.execute(
                        "SELECT *, COALESCE(content #> '{extra,telegram,members}','[]'::jsonb)::text AS members FROM publications WHERE id = %s",
                        (item,),
                    ).fetchone()
                )
                if published is not None and row['published_at'] is None:
                    records.published_at(self.db, published, item)
                    item_status_changed = True
                if identity in enrolled:
                    history_items.append(item)
                if members and set(members) != set(json.loads(row['members'])):
                    needs_fetch = True
                if needs_fetch and row['status'] == 'pending_collection':
                    merged = sorted(set(json.loads(row['members'])) | set(members))
                    if merged != json.loads(row['members']):
                        records.telegram_members(self.db, json.dumps(merged), item)
                        item_status_changed = True
                        saved_items.add(item)
                        effects.fetch[item] = True
                    effects.fetch.setdefault(item, False)
            if item_status_changed:
                status_changed(self.db)
            self.versions.memberships_changed(added_memberships)
            if history_row and not stale_history and (envelope or 'history_enroll' in selection):
                if history_row['restore_unread'] and history_items:
                    enrolled_before = {
                        row[0]
                        for row in self.db.execute(
                            'SELECT item FROM history_members WHERE feed=%s AND item=ANY(%s)', (feed, history_items)
                        )
                    }
                    self.mutations.unviewed_set([item for item in history_items if item not in enrolled_before])
                self.subscriptions.history.enroll(
                    feed, history_items, envelope.selection.scan_complete if envelope else selection['scan_complete']
                )
                if envelope:
                    self.subscriptions.history.telegram_state(feed, envelope.selection)
            if selection and not stale_history:
                self.subscriptions.history.discovery_state(feed, selection)
            effects.processing_items.update(saved_items)
            for item in set(added_memberships) | completed_links:
                effects.parent_notifications[item] = False
            if successful:
                self.subscriptions.details.record(feed, 'updated')
            self.subscriptions.details.description(feed, description)
            self.fault('before_discovery_commit')
            if not stale_history:
                self.subscriptions.save_cursor(feed, cursor)

            return self.effects.register_collection_capture(effects, operation='discover', target=feed)
