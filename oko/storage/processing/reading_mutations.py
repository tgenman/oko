import json
from dataclasses import dataclass
from typing import Literal

from oko.storage.database import Connection
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import records
from oko.storage.library.reader_versions import ReaderVersions
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.processing.processing_input import ProcessingInputs
from oko.storage.transaction import lock_graph, require_transaction


@dataclass(eq=False)
class ReadingMutations:
    db: Connection
    inputs: ProcessingInputs
    subscriptions: SubscriptionRepository
    processing: ProcessingState
    read_versions: ReaderVersions

    def viewed(self, item: str) -> bool:
        return self.viewed_set([item])

    def viewed_set(self, members: list[str]) -> bool:
        require_transaction(self.db)
        members = sorted(set(members))
        lock_graph(self.db)
        rows = self.db.execute(
            'SELECT p.id,p.feed_id,p.viewed FROM publications p JOIN feeds f ON f.id=p.feed_id WHERE NOT f.deleted AND p.id=ANY(%s)',
            (members,),
        ).fetchall()
        if len(rows) != len(members):
            return False
        changed = [row['id'] for row in rows if not row['viewed']]
        if changed:
            records.mark_viewed(self.db, changed)
            for feed in {row['feed_id'] for row in rows if not row['viewed'] and row['feed_id'] is not None}:
                self.subscriptions.details.record(feed, 'marked_read')
            self.read_versions.memberships_changed(changed)
        return True

    def unviewed_set(self, identities: list[str]) -> None:
        require_transaction(self.db)

        lock_graph(self.db)
        selected = self.db.execute(
            'SELECT p.id,p.feed_id,p.processing_metadata FROM publications p JOIN feeds f ON f.id=p.feed_id WHERE NOT f.deleted AND p.viewed AND p.id=ANY(%s)',
            (sorted(set(identities)),),
        ).fetchall()
        stale: dict[str, list[Literal['filter', 'theses']]] = {}
        for row in selected:
            metadata = json.loads(row['processing_metadata'])
            projected = json.loads(row['processing_metadata'])
            self.inputs.mark_stale(row['id'], row['feed_id'], projected)
            self.inputs.repair_missing_subtitles(row['id'])
            stages: tuple[tuple[str, Literal['filter', 'theses']], ...] = (('filter', 'filter'), ('summary', 'theses'))
            for section, kind in stages:
                if projected.get(section, {}).get('stale'):
                    metadata[section]['preserve_stale'] = True
                    stale.setdefault(row['id'], []).append(kind)
            records.restore(self.db, json.dumps(metadata, ensure_ascii=False), row['id'])
        self.read_versions.memberships_changed([row['id'] for row in selected])
        for row in selected:
            item = row['id']
            self.processing.reconcile_accepted_item(item)
            for kind in stale.get(item, []):
                if self.inputs.stage_enabled(item, kind):
                    self.processing.retry_processing(item, kind)
