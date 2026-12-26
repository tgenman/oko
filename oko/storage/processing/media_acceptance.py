import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from oko.collection.adapters import (
    AdapterErrorKind,
    AdapterIssue,
    MediaReference,
)
from oko.storage.database import Connection
from oko.storage.library import records, youtube_media
from oko.storage.library.media import MediaDownload, MediaFiles
from oko.storage.library.publication_document import stored_content
from oko.storage.media_paths import existing_file
from oko.storage.processing.processing_coordination import ProcessingState
from oko.storage.processing.reading_mutations import ReadingMutations
from oko.storage.reader_status import changed as status_changed
from oko.storage.snapshot import saved_content
from oko.storage.transaction import lock_graph, require_transaction
from oko.storage.work.job_repository import failure_status


@dataclass(eq=False)
class MediaAcceptance:
    db: Connection
    media: MediaFiles
    processing: ProcessingState
    mutations: ReadingMutations

    def accept(
        self, media_id: str, download: MediaDownload, actual: MediaReference, staged: tuple[str, Path, int]
    ) -> bool:
        require_transaction(self.db)
        identity, saved, size = staged
        previous = self.db.execute('SELECT * FROM media_files WHERE id = %s', (media_id,)).fetchone()
        if not self.media.current(media_id, download):
            raise ValueError('Media owner changed')
        assert previous is not None
        row = self.db.execute(
            'SELECT content,status FROM publications WHERE id = %s', (download.publication_id,)
        ).fetchone()
        if row is None:
            raise ValueError('Media owner changed')
        content = saved_content(row['content'], mutable=True)
        media = self.media.publication_rows(download.publication_id)
        for value in media:
            if value['id'] == media_id:
                value.update(
                    id=identity,
                    status='ready',
                    reason='',
                    name=actual.name,
                    storage_key=str(saved.relative_to(self.media.root)),
                    size_bytes=size,
                    source_locator=actual.locator,
                    source_url=actual.source_url if actual.source_url is not None else value['source_url'],
                    mime_type=actual.mime_type,
                )
        subtitles = youtube_media.subtitle_id(content) == media_id
        for block in content.get('blocks', []):
            if block.get('type') == 'media' and block.get('media_id') == media_id:
                block['source_url'] = actual.source_url if actual.source_url is not None else previous['source_url']
                if actual.publication_url is not None:
                    block['publication_url'] = actual.publication_url
        if identity != media_id:
            for block in content['blocks']:
                if block.get('media_id') == media_id:
                    block['media_id'] = identity
        lock_graph(self.db)
        if not self.media.current(media_id, download):
            raise ValueError('Media owner changed')
        records.accept_file(
            self.db,
            identity,
            str(saved.relative_to(self.media.root)),
            size,
            actual.locator,
            actual.source_url if actual.source_url is not None else previous['source_url'],
            actual.mime_type,
            actual.name,
            media_id,
        )
        records.content_media(
            self.db,
            json.dumps(stored_content(content), ensure_ascii=False),
            json.dumps([value['id'] for value in media]),
            download.publication_id,
        )
        status_changed(self.db)
        if subtitles:
            self.processing.reconcile_accepted_item(download.publication_id)
        self.processing.notify_parents(download.publication_id)
        self.media.fault('before_media_commit')
        return True

    def _subtitles_absent(self, media_id: str, owner: str, issue: AdapterIssue) -> str | None:
        row = self.db.execute('SELECT content FROM publications WHERE id = %s', (owner,)).fetchone()
        if row is None:
            return None
        content = saved_content(row['content'], mutable=True)
        media = self.media.publication_rows(owner)
        previous = next(value for value in media if value['id'] == media_id)
        identity = str(uuid4()) if previous['storage_key'] else media_id
        for value in media:
            if value['id'] == media_id:
                value.update(id=identity, status='unavailable', reason=issue.message, storage_key=None, size_bytes=None)
        if identity != media_id:
            for block in content['blocks']:
                if block.get('media_id') == media_id:
                    block['media_id'] = identity
        lock_graph(self.db)
        records.unavailable(self.db, identity, media_id)
        records.content_media(
            self.db,
            json.dumps(stored_content(content), ensure_ascii=False),
            json.dumps([value['id'] for value in media]),
            owner,
        )
        self.processing.reconcile_accepted_item(owner)
        self.processing.notify_parents(owner)
        self.processing.sync()
        return identity

    def failed(self, media_id: str, issue: AdapterIssue) -> tuple[str, str] | None:
        require_transaction(self.db)
        owner = self.media.owner(media_id)
        if owner and issue.kind == AdapterErrorKind.notice and issue.code == 'youtube-upcoming':
            self.mutations.viewed(owner)
            return None
        if owner and issue.kind == AdapterErrorKind.notice and issue.code == 'subtitles-unavailable':
            identity = self._subtitles_absent(media_id, owner, issue)
            return (owner, identity) if identity else None
        changed = issue.kind == AdapterErrorKind.media_changed
        status = 'cancelled' if changed else failure_status(issue)
        content = None
        subtitles = False
        keep_file = False
        if owner:
            publication = self.db.execute('SELECT content FROM publications WHERE id = %s', (owner,)).fetchone()
            if publication:
                content = saved_content(publication['content'], mutable=True)
                subtitles = youtube_media.subtitle_id(content) == media_id
                media = self.media.publication_rows(owner)
                old = next((value for value in media if value['id'] == media_id), None)
                keep_file = bool(
                    old
                    and old['status'] == 'ready'
                    and old['storage_key']
                    and existing_file(self.media.root, old['storage_key']) is not None
                )
                for value in media:
                    if value['id'] == media_id:
                        value.update(
                            reason=issue.message,
                            status='ready'
                            if keep_file
                            else 'unavailable'
                            if status == 'unavailable' or changed
                            else 'pending_download',
                        )
        lock_graph(self.db)
        if content is not None:
            assert owner is not None
            records.media_status(
                self.db,
                'ready' if keep_file else 'unavailable' if status == 'unavailable' or changed else 'pending_download',
                media_id,
            )
            records.content(self.db, json.dumps(stored_content(content), ensure_ascii=False), owner)
            status_changed(self.db)
            if subtitles:
                self.processing.reconcile_accepted_item(owner)
            self.processing.notify_parents(owner)
        if content is not None:
            if subtitles:
                self.processing.sync()
        return None
