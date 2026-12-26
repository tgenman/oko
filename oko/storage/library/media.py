"""Individual local files: job ownership, durable acceptance and reader projection."""

import asyncio
import os
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from io import BufferedWriter
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from oko.collection.adapters import (
    ExternalKey,
    ExternalReference,
    MediaReference,
    Platform,
)
from oko.storage.database import Connection
from oko.storage.library import files, material_read
from oko.storage.media_paths import existing_file, resolve_key
from oko.storage.snapshot import reader_now, reading_value

if TYPE_CHECKING:
    from typing_extensions import Buffer


@dataclass(frozen=True)
class MediaDownload:
    publication_id: str
    publication: ExternalReference
    media: MediaReference
    temporary: Path
    final: Path


StagedMedia = tuple[str, Path, int]


class MediaOutput(BufferedWriter):
    """Reject writes after the caller withdraws this download's admission."""

    def __init__(self, path: Path, admitted: Callable[[], bool]) -> None:
        super().__init__(path.open('wb', buffering=0))
        self.admitted = admitted

    def write(self, buffer: 'Buffer') -> int:
        if not self.admitted():
            raise asyncio.CancelledError
        return super().write(buffer)


class MediaFiles:
    def __init__(self, db: Connection, root: Path, clock: Callable[[], float], fault: Callable[[str], None]) -> None:
        self.db = db
        self.root = root
        self.clock = clock
        self.fault = fault
        self.active_paths: set[Path] = set()
        (root / 'media').mkdir(exist_ok=True)
        self.repairs: set[str] = set()
        self.repairing: set[str] = set()

    def publication_rows(self, item: str) -> list[dict[str, Any]]:
        snapshot = material_read.current(self.db)
        rows = (
            snapshot.media[item]
            if snapshot is not None and item in snapshot.media
            else self.db.execute(
                """SELECT m.*,j.id AS reader_job_id,j.status AS reader_job_status,j.reason_message AS reader_reason,j.reason_code AS reader_code
            FROM media_files m LEFT JOIN jobs j ON j.kind='download_media' AND j.item=m.id
            WHERE m.publication_id=%s""",
                (item,),
            )
        )
        values = []
        for row in rows:
            value = dict(row)
            value['reason'] = value['reader_reason'] or (
                'Субтитры недоступны' if value['reader_code'] == 'subtitles_absent' else ''
            )
            values.append(value)
        return values

    @staticmethod
    def url(item: str, media: str) -> str:
        return f'/api/v3/materials/{item}/media/{media}'

    def file(self, item: str, media: str) -> tuple[Path, str] | None:
        row = self.db.execute(
            "SELECT m . * FROM media_files m JOIN publications i ON i . id = m . publication_id WHERE m . id = %s AND m . publication_id = %s AND m . status = 'ready' ",
            (media, item),
        ).fetchone()
        if row and row['storage_key']:
            path = existing_file(self.root, row['storage_key'])
            if path is not None:
                return path, row['mime_type'] or 'application/octet-stream'
        return None

    def visible_file(self, item: str, media: str) -> tuple[Path, str] | None:
        visible = self.db.execute(
            """SELECT 1 FROM publications p WHERE p.id=%s AND (
            EXISTS (SELECT 1 FROM feeds f WHERE f.id=p.feed_id AND NOT f.deleted)
            OR EXISTS (SELECT 1 FROM publication_links l JOIN publications root ON root.id=l.source_publication_id
                JOIN feeds f ON f.id=root.feed_id WHERE l.target_publication_id=p.id AND NOT f.deleted))""",
            (item,),
        ).fetchone()
        return self.file(item, media) if visible else None

    def owner(self, media: str) -> str | None:
        row = self.db.execute('SELECT publication_id FROM media_files WHERE id = %s', (media,)).fetchone()
        return str(row[0]) if row else None

    def publications_for_feed(self, feed: str) -> list[str]:
        rows = self.db.execute(
            'SELECT DISTINCT p.id FROM publications p JOIN media_files m ON m.publication_id=p.id WHERE p.feed_id=%s',
            (feed,),
        ).fetchall()
        return [str(row[0]) for row in rows]

    @reading_value
    def loading(self, item: str) -> bool:
        snapshot = material_read.current(self.db)
        if snapshot and item in snapshot.items:
            now = reader_now(self.clock())
            return any(
                row['status'] == 'running' or row['status'] == 'pending' and row['next'] <= now
                for row in snapshot.media_jobs.get(item, [])
            )
        return (
            self.db.execute(
                "SELECT 1 FROM jobs j JOIN media_files m ON m . id = j . item WHERE m . publication_id = %s AND j . kind = 'download_media' AND ( j . status = 'running' OR j . status = 'pending' AND j . next <= %s ) LIMIT 1",
                (item, reader_now(self.clock())),
            ).fetchone()
            is not None
        )

    def begin(self, identity: str, attempt: str, revalidate: bool) -> MediaDownload | None:
        row = self.db.execute(
            "SELECT m . * , i . platform , i . external_id , i . url FROM media_files m JOIN publications i ON i . id = m . publication_id WHERE m . id = %s AND ( m . status = 'pending_download' OR m . status = 'ready' AND %s = 1 ) ",
            (identity, revalidate),
        ).fetchone()
        if row is None:
            return None
        temporary = self.root / 'staging' / '_media' / (attempt + '-' + secrets.token_hex(8))
        temporary.parent.mkdir(parents=True, exist_ok=True)
        final = self.root / 'media' / row['publication_id'] / str(uuid4())
        self.active_paths.update((temporary, final))
        return MediaDownload(
            row['publication_id'],
            ExternalReference(ExternalKey(Platform(row['platform']), row['external_id']), row['url']),
            MediaReference(
                row['resource_key'],
                row['source_locator'],
                row['name'],
                row['mime_type'],
                row['size_bytes'],
                row['resource_identity'],
                source_url=row['source_url'],
            ),
            temporary,
            final,
        )

    def current(self, identity: str, download: MediaDownload) -> bool:
        row = self.db.execute(
            'SELECT m.*,i.platform,i.external_id FROM media_files m JOIN publications i ON i.id=m.publication_id WHERE m.id=%s',
            (identity,),
        ).fetchone()
        return bool(
            row
            and row['publication_id'] == download.publication_id
            and row['platform'] == download.publication.key.platform.value
            and row['external_id'] == download.publication.key.external_id
            and (
                row['resource_key'],
                row['source_locator'],
                row['name'],
                row['mime_type'],
                row['size_bytes'],
                row['resource_identity'],
            )
            == (
                download.media.key,
                download.media.locator,
                download.media.name,
                download.media.mime_type,
                download.media.size_bytes,
                download.media.resource_identity,
            )
        )

    def stage(self, identity: str, download: MediaDownload, actual: MediaReference) -> tuple[str, Path, int]:
        if not self.current(identity, download):
            raise ValueError('Media owner changed')
        if actual.key != download.media.key or actual.resource_identity != download.media.resource_identity:
            raise ValueError('Media adapter changed the resource identity')
        size = download.temporary.stat().st_size
        if actual.size_bytes is not None and actual.size_bytes != size:
            raise ValueError('Media adapter returned a different size')
        previous = self.db.execute('SELECT * FROM media_files WHERE id = %s', (identity,)).fetchone()
        previous_file = existing_file(self.root, previous['storage_key']) if previous else None
        same = bool(
            download.final.name != identity
            and previous_file
            and files.file_digest(download.temporary) == files.file_digest(previous_file)
        )
        accepted_identity = (
            identity if same or previous and previous['status'] == 'pending_download' else download.final.name
        )
        saved = previous_file if same and previous_file else download.final
        with download.temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        if same:
            download.temporary.unlink()
        else:
            saved.parent.mkdir(parents=True, exist_ok=True)
            os.link(download.temporary, saved)
            download.temporary.unlink()
            files.fsync_directory(saved.parent)
            files.fsync_directory(saved.parent.parent)
        self.fault('after_media_move')
        return accepted_identity, saved, size

    def release(self, download: MediaDownload) -> None:
        self.active_paths.difference_update((download.temporary, download.final))
        download.temporary.unlink(missing_ok=True)

    def retired_file_cleaned(self, key: str | None) -> bool:
        if key is None:
            return True
        path = resolve_key(self.root, key)
        return bool(path is not None and path not in self.active_paths and not path.exists() and not path.is_symlink())

    def cleanup(self) -> None:
        """Runs under Runtime's file admission, outside a database transaction."""
        root = self.root
        referenced = {
            path
            for row in self.db.execute('SELECT storage_key FROM media_files WHERE storage_key IS NOT NULL')
            if (path := resolve_key(root, row[0])) is not None
        }
        for directory in (root / 'media').iterdir():
            if not directory.is_dir() or directory.is_symlink():
                if directory not in self.active_paths and directory not in referenced:
                    directory.unlink()
                continue
            for path in directory.iterdir():
                if path.is_file() and path not in referenced and path not in self.active_paths:
                    path.unlink()
            if not any(directory.iterdir()) and not any(directory in path.parents for path in self.active_paths):
                directory.rmdir()
        staging = root / 'staging' / '_media'
        if staging.is_dir():
            for path in staging.iterdir():
                if path.is_file() and path not in self.active_paths:
                    path.unlink()
        staging_root = root / 'staging'
        for owner in staging_root.iterdir():
            if not owner.is_dir() or owner.is_symlink() or owner.name == '_media':
                continue
            for directory in owner.glob('rebuild-*'):
                if (
                    directory.is_dir()
                    and not directory.is_symlink()
                    and not any(directory == path or directory in path.parents for path in self.active_paths)
                ):
                    shutil.rmtree(directory)

    def repair(self, item: str) -> None:
        """A read can discover missing bytes without writing inside its snapshot."""
        if item not in self.repairing:
            self.repairs.add(item)

    @reading_value
    def item_feed(self, item: str) -> str:
        row = material_read.item(self.db, item)
        if row is None:
            owner = self.owner(item)
            row = material_read.item(self.db, owner) if owner else None
        if row is None:
            raise LookupError('Publication not found')
        if row['reader_feed_id'] is None:
            root = self.db.execute(
                'SELECT i.feed_id AS feed_id FROM publication_links l JOIN publications i ON i.id=l.source_publication_id WHERE l.target_publication_id = %s AND i.feed_id IS NOT NULL ORDER BY i.id LIMIT 1',
                (item,),
            ).fetchone()
            if root:
                return str(root[0])
            return ''
        return str(row['reader_feed_id'])

    def recover_files(self) -> None:
        # No uncommitted publication/file output is promoted on restart.
        staging = self.root / 'staging'
        for path in staging.iterdir():
            if path.name != '_media':
                if path.is_symlink():
                    path.unlink()
                elif path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
