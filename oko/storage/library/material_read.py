"""Bounded, request-local inputs shared by material parts and their admission rules.

Synchronous reading calculations open this scope. Nothing survives it;
write paths use the same accessors against current storage without a snapshot.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from oko.storage.database import Database, Row
from oko.storage.library.publication_document import subtitle_id
from oko.storage.rows import READER_FEED_COLUMNS
from oko.storage.snapshot import reading_value, saved_content


@dataclass
class Inputs:
    db: Database
    items: dict[str, Row] = field(default_factory=dict)
    jobs: dict[str, dict[str, Row]] = field(default_factory=dict)
    media_jobs: dict[str, list[Row]] = field(default_factory=dict)
    media: dict[str, list[Row]] = field(default_factory=dict)
    media_owners: dict[str, str] = field(default_factory=dict)
    feeds: dict[str, Row] = field(default_factory=dict)
    settings: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    state: dict[str, str] = field(default_factory=dict)
    state_keys: set[str] = field(default_factory=set)
    subtitles: dict[str, str | None] = field(default_factory=dict)
    subtitle_owners: dict[str, str] = field(default_factory=dict)
    related_items: dict[str, Row] = field(default_factory=dict)
    children: dict[str, list[Row]] = field(default_factory=dict)
    owners: dict[str, set[str]] = field(default_factory=dict)


_current: ContextVar[Inputs | None] = ContextVar('material_inputs', default=None)


def current(db: Database) -> Inputs | None:
    value = _current.get()
    return value if value is not None and value.db is db else None


_ITEM = f"SELECT i.*, COALESCE(i.content #> '{{extra,telegram,members}}','[]'::jsonb)::text AS members, i.feed_id AS reader_feed_id, CASE WHEN i.status='filter_out' THEN 1 ELSE 0 END AS reader_hidden FROM publications i"
_FEED_COLUMNS = ','.join('f.' + name for name in READER_FEED_COLUMNS)
_BATCH_FEED = (
    'SELECT '
    + _FEED_COLUMNS
    + """, b.binding AS reader_binding,b.binding_raw AS reader_binding_raw,
    COALESCE((SELECT jsonb_agg(jsonb_build_array(
        CASE WHEN s.feed_id IS NOT NULL THEN 'feed' WHEN s.folder_id IS NOT NULL THEN 'folder' ELSE 'oko' END,
        COALESCE(s.feed_id,s.folder_id,'global'), s.field, s.value))
              FROM settings s WHERE (s.folder_id IS NULL AND s.feed_id IS NULL)
                 OR s.folder_id = f.folder_id OR s.feed_id = f.id), '[]'::jsonb) AS reader_settings
    FROM feeds f LEFT JOIN telegram_bindings b ON b.feed = f.id"""
)


@reading_value
def item(db: Database, identity: str) -> Row | None:
    value = current(db)
    if value is not None:
        if identity in value.items:
            return value.items[identity]
        if identity in value.related_items:
            return value.related_items[identity]
    return db.execute(
        f"SELECT i.*, COALESCE(i.content #> '{{extra,telegram,members}}','[]'::jsonb)::text AS members, i.feed_id AS reader_feed_id FROM publications i WHERE i.id = %s",
        (identity,),
    ).fetchone()


@reading_value
def jobs(db: Database, identity: str) -> dict[str, Row]:
    value = current(db)
    return (
        value.jobs.get(identity, {})
        if value and (identity in value.items or identity in value.related_items)
        else {r['kind']: r for r in db.execute('SELECT * FROM jobs WHERE item = %s', (identity,))}
    )


def state(db: Database, key: str) -> str | None:
    value = current(db)
    if value is not None and key in value.state_keys:
        return value.state.get(key)
    row = db.execute('SELECT value FROM state WHERE key = %s', (key,)).fetchone()
    return str(row[0]) if row else None


@contextmanager
def material_inputs(db: Database, identities: set[str], *, cards_only: bool = False) -> Iterator[None]:
    """Bounded inputs for requested materials; independent of foreign data."""
    value = Inputs(db)
    ids = sorted(identities)
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        value.items.update({r['id']: r for r in db.execute(_ITEM + ' WHERE i.id = ANY(%s)', (batch,))})
        for r in db.execute(
            "SELECT j . * , coalesce ( m . publication_id , j . item ) AS reader_item FROM jobs j LEFT JOIN media_files m ON j . kind = 'download_media' AND m . id = j . item WHERE j . item = ANY ( %s ) UNION SELECT j . * , m . publication_id AS reader_item FROM media_files m JOIN jobs j ON j . kind = 'download_media' AND m . id = j . item WHERE m . publication_id = ANY ( %s )",
            (batch, batch),
        ):
            if r['kind'] == 'download_media':
                value.media_jobs.setdefault(r['reader_item'], []).append(r)
            else:
                value.jobs.setdefault(r['reader_item'], {})[r['kind']] = r
        value.media.update({identity: [] for identity in batch})
        for row in db.execute(
            """SELECT m.*,j.id AS reader_job_id,j.status AS reader_job_status,j.reason_message AS reader_reason,j.reason_code AS reader_code
            FROM media_files m LEFT JOIN jobs j ON j.kind='download_media' AND j.item=m.id
            WHERE m.publication_id=ANY(%s)""",
            (batch,),
        ):
            value.media[row['publication_id']].append(row)
        value.children.update({identity: [] for identity in batch})
        for row in db.execute(
            f"SELECT l . source_publication_id AS reader_source , i . * , i.feed_id AS reader_feed_id , j . reason_message AS fetch_error FROM publication_links l JOIN publications i ON i . id = l . target_publication_id LEFT JOIN jobs j ON j . kind = 'fetch' AND j . item = i . id WHERE l . source_publication_id = ANY ( %s ) ORDER BY l . rowid",
            (batch,),
        ):
            value.children[row['reader_source']].append(row)
            value.related_items[row['id']] = row
        if not cards_only:
            for root_id in batch:
                root = value.items.get(root_id)
                rows = ([root] if root is not None else []) + value.children[root_id]
                value.owners[root_id] = {row['feed_id'] for row in rows if row['feed_id'] is not None}
    # Linked publications participate in the same read snapshot. Prefetch their
    # jobs and media in batches before projecting any of their saved content.
    related = sorted(set(value.related_items) - set(value.items))
    for start in range(0, len(related), 400):
        batch = related[start : start + 400]
        value.media.update({identity: [] for identity in batch})
        for row in db.execute(
            "SELECT m.*,j.id AS reader_job_id,j.status AS reader_job_status,j.reason_message AS reader_reason,j.reason_code AS reader_code FROM media_files m LEFT JOIN jobs j ON j.kind='download_media' AND j.item=m.id WHERE m.publication_id=ANY(%s)",
            (batch,),
        ):
            value.media[row['publication_id']].append(row)
        if not cards_only:
            for row in db.execute("SELECT j.* FROM jobs j WHERE j.item=ANY(%s) AND j.kind<>'download_media'", (batch,)):
                value.jobs.setdefault(row['item'], {})[row['kind']] = row
            for row in db.execute(
                "SELECT j.*,m.publication_id AS reader_item FROM jobs j JOIN media_files m ON j.kind='download_media' AND j.item=m.id WHERE m.publication_id=ANY(%s)",
                (batch,),
            ):
                value.media_jobs.setdefault(row['reader_item'], []).append(row)
    value.media_owners = {row['id']: owner for owner, rows in value.media.items() for row in rows}
    if not cards_only:
        feeds = sorted(
            {r['reader_feed_id'] for r in value.items.values() if r['reader_feed_id'] is not None}
            | {feed for owners in value.owners.values() for feed in owners}
        )
        for start in range(0, len(feeds), 400):
            batch = feeds[start : start + 400]
            for row in db.execute(_BATCH_FEED + ' WHERE f.id = ANY(%s)', (batch,)):
                value.feeds[row['id']] = row
                value.settings.setdefault(('oko', 'global'), {})
                value.settings.setdefault(('feed', row['id']), {})
                value.settings.setdefault(('folder', row['folder_id']), {})
                for scope, owner, field, setting in row['reader_settings']:
                    value.settings.setdefault((scope, owner), {})[field] = setting
        keys = ['settings-version', 'processor:codex', 'processor:llamacpp'] + ['settings-version:' + f for f in feeds]
        value.state_keys = set(keys)
        for start in range(0, len(keys), 400):
            batch = keys[start : start + 400]
            value.state.update(
                {
                    r['key']: r['value']
                    for r in db.execute('SELECT key , value FROM state WHERE key = ANY(%s)', (batch,))
                }
            )

    for row in value.items.values() if not cards_only else ():
        try:
            content = saved_content(row['content'])
            identity = subtitle_id(content) if 'youtube' in content.get('extra', {}) else None
            if identity is not None:
                value.subtitles[identity] = None
        except (ValueError, KeyError, TypeError, AttributeError):
            # A corrupt resource is reported by its own projection; it must not
            # prevent other resources in the same batch from being read.
            continue
    subtitle_ids = sorted(value.subtitles)
    for start in range(0, len(subtitle_ids), 400):
        batch = subtitle_ids[start : start + 400]
        for row in db.execute(
            "SELECT id,storage_key,publication_id FROM media_files WHERE status='ready' AND id=ANY(%s)", (batch,)
        ):
            value.subtitles[row['id']] = row['storage_key']
            value.subtitle_owners[row['id']] = row['publication_id']
    token = _current.set(value)
    try:
        yield
    finally:
        _current.reset(token)
