"""Persist one collected publication in the caller's transaction."""

from collections.abc import Callable
from dataclasses import dataclass

from oko.collection.adapter_errors import source_error
from oko.collection.adapters import AdapterErrorKind, AdapterException, AdapterIssue, PublicationContent
from oko.collection.contracts import SourceError
from oko.domain.collection import CollectionEffects
from oko.storage.database import Connection, expect_row
from oko.storage.library import memberships, records
from oko.storage.processing.publications import Publications
from oko.storage.transaction import lock_graph, require_write, rollback_on_error
from oko.storage.work.collection_diagnostics import CollectionDiagnostics
from oko.storage.work.job_repository import JobRepository


@dataclass(eq=False)
class CollectedPublicationRepository:
    db: Connection
    publications: Publications
    capture: JobRepository
    fault: Callable[[str], None]

    def accept_content(self, item: str, value: PublicationContent) -> tuple[SourceError | None, CollectionEffects]:
        with rollback_on_error(self.db):
            require_write(self.db)
            effects = CollectionDiagnostics()
            if not memberships.exists(self.db, item):
                return None, self.capture.register_collection_capture(effects, operation='fetch', target=item)
            issues = [issue for issue in value.issues if issue.kind != AdapterErrorKind.notice]
            priority = {AdapterErrorKind.source_wait: 3, AdapterErrorKind.temporary: 2}
            issue = max(
                issues,
                key=lambda candidate: (
                    priority.get(candidate.kind, 1),
                    candidate.retry_at.timestamp() if candidate.retry_at else 0,
                ),
                default=None,
            )
            if value.needs_fetch and issue is None:
                issue = AdapterIssue(
                    'publication-incomplete',
                    'Публикация ожидает сбора',
                    AdapterErrorKind.temporary,
                    value.metadata.reference,
                )
            error = source_error(AdapterException(issue)) if issue else None
            prepared = self.publications.preparation.prepare_content(item, value)
            self.fault('after_file_move')
            lock_graph(self.db)
            if not memberships.exists(self.db, item):
                return None, self.capture.register_collection_capture(effects, operation='fetch', target=item)
            self.publications.identify(item, value.metadata.reference, effects=effects)
            previous = expect_row(self.db.execute('SELECT content FROM publications WHERE id=%s', (item,)).fetchone())
            old_text = [
                block.get('text', '')
                for block in previous['content'].get('blocks', [])
                if block.get('type') == 'text' and block.get('role') == 'body' and block.get('text')
            ]
            new_text = '\n'.join(
                block.get('text', '')
                for block in prepared.content.get('blocks', [])
                if block.get('type') == 'text' and block.get('role') == 'body'
            )
            preserve = bool(error and old_text and any(text not in new_text for text in old_text))
            if not preserve:
                self.publications.publish(item, prepared, effects)
            if error or value.needs_fetch:
                records.pending(self.db, item)
            self.fault('collection_after_publication_write')
            effects.parent_notifications[item] = item in effects.title_only_changes
            effects.processing_items.add(item)
            effects.sync_processing = True
            effects.refresh_status.add(item)
            return error, self.capture.register_collection_capture(effects, operation='fetch', target=item)
