"""Latest Publication and results in the database; files belong to MediaFile.

All supported sources use the same current storage.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass

from oko.collection.adapters import ExternalReference
from oko.domain.publication import PublicationIdentityConflict
from oko.storage.database import Connection, expect_row
from oko.storage.library import publication_links, records
from oko.storage.library.preparation import Preparation, PreparedPublication
from oko.storage.library.publication_document import stored_content
from oko.storage.processing import processing_input as publication_input
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.processing.processing_input import ProcessingInputs
from oko.storage.reader_status import changed as status_changed
from oko.storage.snapshot import saved_content
from oko.storage.transaction import lock_graph
from oko.storage.work import transitions
from oko.storage.work.collection_diagnostics import CollectionDiagnostics


@dataclass(eq=False)
class Publications:
    db: Connection
    inputs: ProcessingInputs
    preparation: Preparation
    processing: ProcessingState
    wall_clock: Callable[[], float]

    def identify(self, item: str, ref: ExternalReference, *, effects: CollectionDiagnostics | None = None) -> None:
        db = self.db
        row = expect_row(
            db.execute('SELECT platform,external_id,url FROM publications WHERE id=%s', (item,)).fetchone()
        )
        if row['url'] != ref.url:
            lock_graph(db)
            row = expect_row(
                db.execute('SELECT platform,external_id,url FROM publications WHERE id=%s', (item,)).fetchone()
            )
        if (row['platform'], row['external_id']) != (ref.key.platform.value, ref.key.external_id):
            raise PublicationIdentityConflict(
                publication_id=item,
                old_platform=row['platform'],
                old_external_id=row['external_id'],
                new_platform=ref.key.platform.value,
                new_external_id=ref.key.external_id,
            )
        if row['url'] != ref.url:
            records.change_url(db, ref.url, item)
            status_changed(db)
            if effects is None:
                self.processing.invalidate_source_metadata_inputs(item)
            else:
                effects.source_url_changes.add(item)

    def publish(
        self,
        item: str,
        prepared: PreparedPublication,
        effects: CollectionDiagnostics,
        *,
        preserve_processing: bool = False,
    ) -> None:
        """Called in the accepting transaction, after durable media preparation."""
        content, media = prepared.content, prepared.media
        old = expect_row(
            self.db.execute(
                'SELECT content,platform,title,status,feed_id FROM publications WHERE id=%s', (item,)
            ).fetchone()
        )
        links_changed = (
            False
            if preserve_processing
            else publication_links.sync(self.db, self.wall_clock, item, prepared.links, effects)
        )
        content['blocks'] = [block for block in content.get('blocks', []) if block.get('type') != 'publication']
        content['blocks'].extend(
            dict(type='publication', publication_id=row['id'], source_url=row['url'])
            for row in publication_links.children(self.db, item)
        )
        previous = saved_content(old['content'])
        previous_title = old['title']
        same = (
            not links_changed
            and publication_input.blocks(previous) == publication_input.blocks(content)
            and previous_title == prepared.title
        )
        retained = {row['id'] for row in media}
        removed = [
            row['id']
            for row in self.db.execute('SELECT id FROM media_files WHERE publication_id = %s', (item,))
            if row['id'] not in retained
        ]
        if removed:
            transitions.retire(
                self.db,
                removed,
                "SELECT 'download_media',m.id,'cancelled',jsonb_build_object('retired_media_key',m.storage_key)\n                FROM media_files m WHERE m.id=ANY(%s)",
            )
        records.delete_media(self.db, item)
        for row in media:
            if (
                row['status'] == 'unavailable'
                and row.get('reader_code') != 'subtitles_absent'
                and row.get('reason')
                and row.get('reader_reason') != row['reason']
            ):
                effects.unavailable_media[row['id']] = ('media-unavailable', row['reason'])
            records.insert_media(self.db, row)
        effects.media.add(item)

        persisted = stored_content(content)
        status_changed(self.db)
        records.publish(
            self.db,
            json.dumps(persisted, ensure_ascii=False),
            json.dumps([r['id'] for r in media]),
            prepared.title,
            (old['status'] if old['feed_id'] is not None else 'ready') if preserve_processing else 'pending_filtering',
            item,
        )
        if old['title'] != prepared.title:
            title_only = not links_changed and publication_input.blocks(previous) == publication_input.blocks(content)
            if title_only:
                effects.title_only_changes.add(item)
            effects.source_title_changes[item] = title_only
        if not preserve_processing and previous and old['platform'] != 'youtube' and previous_title != prepared.title:
            metadata_row = expect_row(
                self.db.execute('SELECT processing_metadata FROM publications WHERE id = %s', (item,)).fetchone()
            )
            metadata = json.loads(metadata_row[0])
            for operation in ('filter', 'summary'):
                if operation in metadata:
                    metadata[operation].setdefault('source_title', previous_title)
            records.metadata(self.db, json.dumps(metadata, ensure_ascii=False), item)
        if not preserve_processing and same and previous:
            filtered_row = expect_row(
                self.db.execute('SELECT filtered_content FROM publications WHERE id = %s', (item,)).fetchone()
            )
            filtered = json.loads(filtered_row[0])
            if filtered:
                result = dict(
                    hidden=filtered.get('hidden', False),
                    reason=filtered['reason'],
                    removed=[r['text'] for r in filtered['removed']],
                )
                refreshed = publication_input.filtered(self.inputs.content(item), item, result)
                records.filtered(self.db, json.dumps(refreshed, ensure_ascii=False), item)
        if not preserve_processing:
            self.processing.results.reconcile(item)
        effects.parent_notifications[item] = item in effects.title_only_changes
