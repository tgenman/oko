import json
import re
import secrets
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from oko.collection.rss import normalized
from oko.collection.telegram.adapter import reference
from oko.collection.youtube.adapter import feed_reference
from oko.processing.config import ProcessorConfig
from oko.processing.execution import CodexSettings
from oko.storage.database import INTEGRITY_ERRORS, Connection, Row, expect_row
from oko.storage.feeds.details import FeedDetails
from oko.storage.feeds.feed_facts import feed_facts
from oko.storage.feeds.history import History
from oko.storage.feeds.settings_repository import SettingsRepository
from oko.storage.feeds.source_configuration import changed as source_changed
from oko.storage.feeds.telegram import TelegramAccess
from oko.storage.library import material_read, records
from oko.storage.reader_status import changed as status_changed
from oko.storage.rows import READER_FEED_COLUMNS
from oko.storage.snapshot import reading_value
from oko.storage.transaction import begin_write, lock_graph, require_transaction
from oko.storage.work import transitions
from oko.storage.work.job_repository import JobRepository
from oko.subscriptions.history import InitialHistory
from oko.subscriptions.subscriptions import (
    DEFAULT_FEED_REFRESH_MINUTES,
    DEFAULTS,
    AddFeed,
    FeedPatch,
    FolderConflict,
    Overrides,
    identify,
)
from oko.subscriptions.telegram import TelegramConflict


class SubscriptionRepository:
    def __init__(
        self,
        db: Connection,
        queue: JobRepository,
        *,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._feed_batch: dict[str, dict[str, Any]] | None = None
        self.db = db
        self.queue = queue
        self.history = History(db)

        self.settings = SettingsRepository(db)
        self.details = FeedDetails(db, wall_clock)
        self.telegram = TelegramAccess(db)

    def source_revision(self) -> int:
        row = self.db.execute("SELECT value FROM state WHERE key = 'sources-version'").fetchone()
        return int(row[0]) if row else 0

    @reading_value
    def folders(self) -> list[dict[str, Any]]:
        folders = [dict(row) for row in self.db.execute('SELECT * FROM folders ORDER BY position , id')]

        def order(folder: dict[str, Any]) -> tuple[int, int]:
            prefix = re.match(r'^(\d+)\s', folder['title'])
            return (0, int(prefix[1])) if prefix else (1, folder['position'])

        return sorted(folders, key=order)

    def ensure_folder(self, title: str) -> str:
        """Resolve a creation label; all stored relationships use the opaque ID.

        The caller owns the transaction enclosing folder and feed creation.
        Never derive identity from a mutable title or reuse a deleted ID.
        """
        self.db.execute(
            'INSERT INTO folders VALUES ( %s , %s , %s ) ON CONFLICT DO NOTHING',
            (secrets.token_hex(16), title, len(self.folders())),
        )
        return str(expect_row(self.db.execute('SELECT id FROM folders WHERE title = %s', (title,)).fetchone())[0])

    def rename_folder(self, identity: str, title: str) -> dict[str, Any]:
        require_transaction(self.db)
        begin_write(self.db)
        self.check_owner('folder', identity)
        try:
            self.db.execute('UPDATE folders SET title = %s WHERE id = %s', (title.strip(), identity))
        except INTEGRITY_ERRORS:
            raise FolderConflict('folder_name_conflict', 'A folder with this name already exists.') from None
        return next(folder for folder in self.folders() if folder['id'] == identity)

    def remove_folder(self, identity: str) -> None:
        require_transaction(self.db)
        begin_write(self.db)
        self.check_owner('folder', identity)
        if self.db.execute('SELECT 1 FROM feeds WHERE folder_id = %s AND NOT deleted LIMIT 1', (identity,)).fetchone():
            raise FolderConflict('folder_not_empty', 'Move or delete all feeds before deleting this folder.')
        self.clear_settings('folder', identity)
        self.db.execute('DELETE FROM folders WHERE id = %s', (identity,))

    def feeds(
        self,
        identity: str | None = None,
        *,
        folder: str | None = None,
        transport: str | None = None,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        return self._feed_basics(identity, folder, transport, include_deleted)

    @reading_value
    def _feed_basics(
        self, identity: str | None, folder: str | None, transport: str | None, include_deleted: bool
    ) -> list[dict[str, Any]]:
        conditions, parameters = ([] if include_deleted else ['NOT deleted']), []
        if identity is not None:
            conditions.append('id = %s')
            parameters.append(identity)
        if folder is not None:
            conditions.append('folder_id = %s')
            parameters.append(folder)
        if transport is not None:
            conditions.append('transport = %s')
            parameters.append(transport)
        query = (
            'SELECT '
            + ','.join(READER_FEED_COLUMNS)
            + ' FROM feeds'
            + (' WHERE ' + ' AND '.join(conditions) if conditions else '')
            + ' ORDER BY sort_order'
        )
        return [self._feed_base(row) for row in self.db.execute(query, parameters)]

    @reading_value
    def feeds_with_history(
        self,
        identity: str | None = None,
        *,
        folder: str | None = None,
        transport: str | None = None,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        return self._feeds_with_history(
            self.feeds(identity, folder=folder, transport=transport, include_deleted=include_deleted)
        )

    def feeds_many(self, identities: set[str]) -> list[dict[str, Any]]:
        rows: list[Row] = []
        ids = sorted(identities)
        for start in range(0, len(ids), 400):
            batch = ids[start : start + 400]
            rows.extend(
                self.db.execute(
                    f'SELECT {",".join(READER_FEED_COLUMNS)} FROM feeds WHERE NOT deleted AND id IN ( {",".join(("%s" for _ in batch))} ) ORDER BY sort_order',
                    batch,
                )
            )
        return self._feeds_with_history([self._feed_base(row) for row in rows])

    def _feeds_with_history(self, feeds: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [feed for start in range(0, len(feeds), 400) for feed in self._feed_values(feeds[start : start + 400])]

    def _feed_values(self, feeds: list[dict[str, Any]]) -> list[dict[str, Any]]:
        identities = [feed['id'] for feed in feeds]
        if not identities:
            return []
        histories = self.history.statuses(identities)
        batch = {}
        for feed in feeds:
            batch[feed['id']] = self._history_feed(feed, histories.get(feed['id']))
        previous = self._feed_batch
        self._feed_batch = batch
        try:
            # Prime the existing request-local @reading_value cache. No values
            # remain on Subscriptions after this synchronous assembly.
            return [self._feed(identity) for identity in identities]
        finally:
            self._feed_batch = previous

    @reading_value
    def _feed(self, identity: str) -> dict[str, Any]:
        if self._feed_batch is not None and identity in self._feed_batch:
            return self._feed_batch[identity]
        row = self.db.execute(
            'SELECT ' + ','.join(READER_FEED_COLUMNS) + ' FROM feeds WHERE id = %s', (identity,)
        ).fetchone()
        if row is None:
            raise LookupError('Фид не найден')
        return self._history_feed(self._feed_base(row), self.history.statuses([identity]).get(identity))

    @staticmethod
    def _history_feed(feed: dict[str, Any], history: dict[str, Any] | None) -> dict[str, Any]:
        return dict(feed, initial_history=history)

    @staticmethod
    def _feed_base(row: Row) -> dict[str, Any]:
        feed = feed_facts(row)
        if row['avatar_digest']:
            feed['avatar_url'] = '/api/v3/feeds/' + feed['id'] + '/avatar/' + row['avatar_digest']
        return feed

    def add_feed(self, body: AddFeed) -> dict[str, Any]:
        require_transaction(self.db)
        identity, kind, connection = identify(body.url)
        if kind not in ('rss', 'youtube'):
            raise ValueError('Для Telegram используйте подключение Telegram-источника')
        old = self.existing_feed(body.url)
        if old:
            return old
        deleted = self.db.execute('SELECT id FROM feeds WHERE identity=%s AND deleted', (identity,)).fetchone()
        if deleted:
            return self.restore_feed(deleted['id'], body.folder, body.initial_history)
        title = body.title or urlsplit(body.url).hostname or 'RSS'
        identity_id = self.new_feed_id()

        lock_graph(self.db)
        folder = self.ensure_folder(body.folder)
        self.db.execute(
            'INSERT INTO feeds ( id , identity , title , kind , folder_id , original_urls , connection , transport , public_ai ) VALUES ( %s , %s , %s , %s , %s , %s , %s , %s , %s )',
            (identity_id, identity, title, kind, folder, [body.url], connection, kind, kind == 'youtube'),
        )
        source_changed(self.db)
        self.details.created(identity_id)
        self.history.configure(identity_id, body.initial_history)
        return self.feeds_with_history(identity_id)[0]

    def restore_feed(self, identity: str, folder: str, history: Any) -> dict[str, Any]:
        lock_graph(self.db)
        folder_id = self.ensure_folder(folder)
        if not self.db.execute(
            'UPDATE feeds SET deleted=false,folder_id=%s WHERE id=%s AND deleted', (folder_id, identity)
        ).rowcount:
            raise ValueError('Фид уже восстановлен')
        self.history.start(identity, history, restore=True)
        self.queue.restore_feed_discovery(identity)
        source_changed(self.db)
        return self.feeds_with_history(identity)[0]

    def new_feed_id(self) -> str:
        return str(uuid4())

    def existing_feed(self, url: str) -> dict[str, Any] | None:
        identity, _, _ = identify(url)
        feed = next((feed for feed in self.feeds() if feed['identity'] == identity), None)
        return self._feeds_with_history([feed])[0] if feed else None

    def check_owner(self, scope: str, owner: str) -> None:
        if scope == 'oko' and owner == 'global':
            return
        table = {'folder': 'folders', 'feed': 'feeds'}.get(scope)
        if not table or not self.db.execute(f'SELECT id FROM {table} WHERE id = %s', (owner,)).fetchone():
            raise LookupError('Настройка не найдена')

    def check_visible_owner(self, scope: str, owner: str) -> None:
        self.check_owner(scope, owner)
        if (
            scope == 'feed'
            and not self.db.execute('SELECT 1 FROM feeds WHERE id=%s AND NOT deleted', (owner,)).fetchone()
        ):
            raise LookupError('Настройка не найдена')

    def feed_refresh_minutes(self) -> int:
        return int(self._settings('oko', 'global').get('feed_refresh_minutes', DEFAULT_FEED_REFRESH_MINUTES))

    def resume_history(self, feed: str) -> None:
        require_transaction(self.db)
        lock_graph(self.db)
        self.history.pause(feed, False)

    def telegram_http_settings(self) -> dict[str, Any]:
        values = self._settings('oko', 'global')
        return dict(
            value=float(values.get('telegram_http_rps', 2.0)),
            origin=dict(scope='oko', owner='global') if 'telegram_http_rps' in values else dict(scope='default'),
        )

    def retry_settings(self) -> dict[str, int]:
        values = self._settings('oko', 'global')
        return dict(
            initial_seconds=int(values.get('retry_initial_seconds', 60)),
            max_seconds=int(values.get('retry_max_seconds', 3600)),
        )

    def validate_retry_settings(self, patch: dict[str, Any]) -> None:
        effective = self.retry_settings()
        defaults = dict(initial_seconds=60, max_seconds=3600)
        for name in ('initial_seconds', 'max_seconds'):
            if 'retry_' + name in patch:
                value = patch['retry_' + name]
                effective[name] = defaults[name] if value is None else value
        if effective['initial_seconds'] > effective['max_seconds']:
            raise ValueError('Максимальная задержка должна быть не меньше начальной')

    @reading_value
    def _settings(self, scope: str, owner: str) -> dict[str, Any]:
        return self.settings.values(scope, owner)

    @reading_value
    def effective(self, scope: str, owner: str, *, details: bool = True) -> dict[str, Any]:
        if details or scope != 'feed':
            self.check_owner(scope, owner)
        feed = (self._feed(owner) if details else self.settings.feed_values(owner)) if scope == 'feed' else None
        return self._effective_value(scope, owner, feed)

    def effective_feeds(self) -> dict[str, dict[str, Any]]:
        # This settings projection needs only inheritance owners and source kind.
        # Loading reader details would also decode unrelated history and profiles.
        feeds = [dict(row) for row in self.db.execute('SELECT id,kind,folder_id FROM feeds ORDER BY sort_order')]
        settings: dict[tuple[str, str], dict[str, Any]] = {}
        for row in self.db.execute(
            """SELECT CASE WHEN feed_id IS NOT NULL THEN 'feed' WHEN folder_id IS NOT NULL THEN 'folder' ELSE 'oko' END AS scope,
                COALESCE(feed_id,folder_id,'global') AS owner,field,value FROM settings
            WHERE (folder_id IS NULL AND feed_id IS NULL) OR feed_id=ANY(%s) OR folder_id=ANY(%s)""",
            ([feed['id'] for feed in feeds], list({feed['folder_id'] for feed in feeds})),
        ):
            settings.setdefault((row['scope'], row['owner']), {})[row['field']] = row['value']
        return {feed['id']: self._effective_value('feed', feed['id'], feed, settings) for feed in feeds}

    def _effective_value(
        self,
        scope: str,
        owner: str,
        feed: dict[str, Any] | Row | None,
        settings: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        chain = [('oko', 'global')]
        if scope == 'feed':
            assert feed is not None
            folder = feed['folder_id']
            chain.append(('folder', folder))
        if scope != 'oko':
            chain.append((scope, owner))
        defaults = {**DEFAULTS, 'feed_refresh_minutes': DEFAULT_FEED_REFRESH_MINUTES} if scope == 'oko' else DEFAULTS
        values = {field: dict(value=value, scope='default', owner=None) for field, value in defaults.items()}
        if feed is not None and feed['kind'] == 'youtube':
            values['theses']['value'] = True
        overrides = {}
        for level, identity in chain:
            source = settings.get((level, identity), {}) if settings is not None else self._settings(level, identity)
            for field, value in source.items():
                if field not in defaults:
                    continue
                values[field] = dict(value=value, scope=level, owner=identity)
                if (level, identity) == (scope, owner):
                    overrides[field] = value
        # Existing libraries have only prompt overrides. Derive the old setting
        # until the migration writes explicit switches at each saved scope.
        if values['filter_enabled']['scope'] == 'default' and values['prompt_filters']['scope'] != 'default':
            prompt = values['prompt_filters']
            values['filter_enabled'] = dict(
                value=bool(prompt['value'].strip()), scope=prompt['scope'], owner=prompt['owner']
            )
        result: dict[str, Any] = dict(effective=values, overrides=overrides)
        if scope == 'feed':
            assert feed is not None
            result['feed'] = feed
        return result

    def update_settings(self, scope: str, owner: str, patch: Overrides) -> dict[str, Any]:
        require_transaction(self.db)
        self.check_owner(scope, owner)
        self.validate_retry_settings(patch.model_dump(exclude_unset=True))
        if patch.model_fields_set & {'filter_enabled', 'prompt_filters', 'theses', 'prompt_theses', 'processor'}:
            lock_graph(self.db)
        before = self.settings.values(scope, owner)
        self.settings.patch(scope, owner, patch.model_dump(exclude_unset=True))
        after = self.settings.values(scope, owner)
        if scope == 'feed' and before != after:
            self.details.record(owner, 'modified')
        return self.effective(scope, owner)

    def clear_settings(self, scope: str, owner: str) -> None:
        self.settings.clear(scope, owner)

    def youtube_theses(self, feed_id: str) -> bool:
        settings = self.effective('feed', feed_id, details=False)
        return bool(
            settings['feed']['kind'] == 'youtube'
            and (settings['feed']['importance'] == 'high' or settings['effective']['theses']['value'])
        )

    def update_feed(self, feed_id: str, patch: FeedPatch) -> dict[str, Any]:
        require_transaction(self.db)
        self.check_owner('feed', feed_id)
        feed = next(f for f in self.feeds() if f['id'] == feed_id)
        values = patch.model_dump(exclude_unset=True)
        if any(value is None for field, value in values.items() if field != 'transport'):
            raise ValueError('Поле не может быть пустым')
        folder_title = values.pop('new_folder', None)
        if folder_title is not None:
            folder_title = folder_title.strip()
            if 'folder_id' in values:
                raise ValueError('Choose an existing folder or create a new one, not both.')
        if 'folder_id' in values:
            self.check_owner('folder', values['folder_id'])
        if feed['kind'] == 'telegram' and 'transport' in values:
            raise ValueError('Способ доступа неизменяем; удалите фид и добавьте заново')
        transport = values.get('transport')
        if transport == 'telegram' and feed['kind'] != 'telegram':
            raise ValueError('Telegram-источник не распознан')
        if transport == 'youtube' and feed['kind'] != 'youtube':
            raise ValueError('YouTube-источник не распознан')
        if transport == 'rss' and feed['kind'] == 'youtube':
            raise ValueError('Для этого источника нет RSS-подключения')
        if patch.model_fields_set & {'folder_id', 'new_folder', 'importance', 'public_ai', 'transport'}:
            lock_graph(self.db)
        if folder_title is not None:
            begin_write(self.db)
            if self.db.execute('SELECT 1 FROM folders WHERE title = %s', (folder_title,)).fetchone():
                raise ValueError('A folder with this name already exists.')
            values['folder_id'] = self.ensure_folder(folder_title)
        changed = any(feed.get(field) != value for field, value in values.items())
        source_fields = (
            'folder_id',
            'kind',
            'identity',
            'original_urls',
            'connection',
            'transport',
            'importance',
            'public_ai',
            'telegram_peer',
            'telegram_username',
        )
        source_modified = any(field in source_fields and feed.get(field) != value for field, value in values.items())
        for field, value in values.items():
            self.db.execute(f'UPDATE feeds SET {field} = %s WHERE id = %s', (value, feed_id))
        if 'transport' in values and values['transport'] != feed['transport']:
            connection = 'ambiguous' if feed['kind'] == 'unresolved' and transport is None else 'needs_connection'
            self.db.execute('UPDATE feeds SET connection = %s WHERE id = %s', (connection, feed_id))
        if changed:
            self.details.record(feed_id, 'modified')
        if 'title' in values and feed.get('title') != values['title']:
            status_changed(self.db)
        if source_modified:
            source_changed(self.db)
        return self.feeds_with_history(feed_id)[0]

    def cursor(self, feed: str) -> str | None:
        row = self.db.execute('SELECT cursor FROM feeds WHERE id = %s', (feed,)).fetchone()
        return str(row[0]) or None if row else None

    def feed_status(self, feed: str, **state: Any) -> None:
        if not self.db.in_transaction:
            raise RuntimeError('Feed status requires an owning transaction')
        self.db.execute(
            'INSERT INTO state VALUES ( %s , %s ) ON CONFLICT ( key ) DO UPDATE SET value = excluded . value',
            ('feed-status:' + feed, json.dumps(state)),
        )

    def work_enabled(self) -> bool:
        row = self.db.execute("SELECT value FROM state WHERE key = 'work-enabled'").fetchone()
        return row is None or row['value'] != 'false'

    def set_work_enabled(self, enabled: bool) -> None:
        require_transaction(self.db)
        self.db.execute(
            "INSERT INTO state VALUES ( 'work-enabled' , %s ) ON CONFLICT ( key ) DO UPDATE SET value = excluded . value",
            ('true' if enabled else 'false',),
        )

    def codex_config(self) -> CodexSettings | None:
        value = self.settings.state_value('processor:codex')
        return CodexSettings.model_validate_json(value) if value else None

    @reading_value
    def processor_config(self) -> ProcessorConfig | None:
        value = self.settings.state_value('processor:llamacpp')
        return ProcessorConfig.model_validate_json(value) if value else None

    @reading_value
    def settings_version(self, feed: str | None = None) -> int:
        keys = ['settings-version'] + (['settings-version:' + feed] if feed else [])
        return max((int(value) for key in keys if (value := material_read.state(self.db, key)) is not None), default=0)

    def change_history(self, feed: str, selection: InitialHistory | None) -> dict[str, Any]:
        require_transaction(self.db)
        self.check_owner('feed', feed)
        configured = next(f for f in self.feeds() if f['id'] == feed)
        if configured['transport'] not in ('rss', 'youtube') and not self.feed(feed):
            raise ValueError('Догрузка доступна подключённому RSS/Atom или YouTube-фиду')
        if self.feed(feed) and selection and selection.mode != 'count':
            raise ValueError('Догрузка YouTube поддерживает последние N видео')
        result = self.history.start(feed, selection) if selection else self.history.cancel(feed)
        return result

    def remove_feed(self, feed: str) -> None:
        require_transaction(self.db)
        self.check_owner('feed', feed)
        lock_graph(self.db)
        if self.db.execute('UPDATE feeds SET deleted=true WHERE id=%s AND NOT deleted', (feed,)).rowcount:
            self.queue.suspend_removed_feed_discovery(feed)
            source_changed(self.db)

    def connect_telegram(
        self, binding: dict[str, Any], info: dict[str, Any], source: str, folder: str, history: InitialHistory | None
    ) -> dict[str, Any]:
        require_transaction(self.db)
        lock_graph(self.db)
        with self.db:
            begin_write(self.db)
            claims = self.telegram.claims(info)
            duplicates = self.telegram.conflicts(claims, info.get('peer'))
            if duplicates:
                deleted = [
                    row[0]
                    for row in self.db.execute('SELECT id FROM feeds WHERE deleted AND id=ANY(%s)', (duplicates,))
                ]
                if len(duplicates) == 1 and deleted == duplicates:
                    restored: dict[str, Any] = self.restore_feed(duplicates[0], folder, history or InitialHistory())
                    return restored
                raise TelegramConflict(
                    'duplicate_source', self.telegram.duplicates(duplicates), 'Источник уже подключён'
                )
            identity = self.new_feed_id()
            folder_id = self.ensure_folder(folder)
            self.db.execute(
                "INSERT INTO feeds ( id , identity , title , kind , folder_id , original_urls , connection , transport , telegram_peer , telegram_username ) VALUES ( %s , %s , %s , 'telegram' , %s , %s , 'connected' , %s , %s , %s )",
                (
                    identity,
                    'telegram-instance:' + identity,
                    info['title'],
                    folder_id,
                    [source],
                    None,
                    info.get('peer'),
                    info.get('username'),
                ),
            )
            source_changed(self.db)
            self.details.created(identity)
            self.details.description(identity, info.get('description'))
            self.telegram.put_binding(identity, binding)
            self.telegram.save_metadata(identity, info)
            for claim in claims:
                self.telegram.claim(identity, claim, 'public preview')
            if history is not None:
                self.history.configure(identity, history)
        result: dict[str, Any] = self.feeds_with_history(identity)[0]
        return result

    def change_telegram_access(self, feed: str, binding: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
        require_transaction(self.db)
        begin_write(self.db)
        lock_graph(self.db)
        self.check_owner('feed', feed)
        self.telegram.change_access(feed, binding, info)
        self.details.record(feed, 'modified')
        result = dict(self.feeds_with_history(feed)[0])
        self.configure_feed(feed)
        self.changed_adapter(feed)
        return result

    def feed(self, feed: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM feeds WHERE id = %s AND adapter IN ( 'telegram_web_adapter' , 'rss_adapter' , 'youtube_adapter' )",
                (feed,),
            ).fetchone()
            is not None
        )

    def sync_feeds(self, feeds: list[str]) -> None:
        require_transaction(self.db)
        if self.db.execute("SELECT 1 FROM state WHERE key = 'publication-pipeline'").fetchone():
            for feed in feeds:
                self.configure_feed(feed)

    def configure_feed(self, feed: str) -> None:
        row = self.db.execute(
            'SELECT transport,kind,original_urls,config::text AS config,telegram_username,telegram_peer FROM feeds WHERE id = %s',
            (feed,),
        ).fetchone()
        binding = self.telegram.binding(feed)
        transport = row['transport'] or row['kind'] if row else None
        if row and transport in ('rss', 'youtube'):
            urls = row['original_urls']
            if isinstance(urls, str):
                urls = json.loads(urls)
            url = normalized(urls[0])
            platform, external_id, adapter = 'rss', url, 'rss_adapter'
            if transport == 'youtube':
                ref = feed_reference(url)
                platform, external_id, adapter = 'youtube', ref.key.external_id, 'youtube_adapter'
                url = ref.url
            self.db.execute(
                "UPDATE feeds SET platform = %s , external_id = %s , url = %s , adapter = %s , config = '{}' , enabled = %s WHERE id = %s",
                (platform, external_id, url, adapter, int(row['transport'] is not None), feed),
            )
            return
        if not row or not binding or binding['kind'] != 'web':
            return
        url = reference('https://t.me/s/' + binding['username']).url
        external_id = str(row['telegram_peer']) if row['telegram_peer'] is not None else url
        self.db.execute(
            "UPDATE feeds SET platform = 'telegram' , external_id = %s , url = %s , adapter = 'telegram_web_adapter' , config = %s::jsonb WHERE id = %s",
            (external_id, url, json.dumps({**json.loads(row['config']), **binding}), feed),
        )

    def changed_adapter(self, feed: str) -> None:
        """Invalidate old opaque descriptions atomically with a binding change."""
        db = self.db
        db.execute("UPDATE feeds SET cursor = '' WHERE id = %s", (feed,))

        transitions.invalidate_adapter(
            db,
            feed,
            "SELECT 'download_media',m.id,'unavailable','media-metadata-changed','Обновляется описание вложения после смены доступа',current_setting('oko.wall')::double precision\n            FROM media_files m JOIN publications p ON p.id=m.publication_id\n            WHERE p.feed_id=%s AND m.status<>'ready'",
        )
        records.invalidate_media(db, feed)
        records.invalidate_publications(db, feed)

    def advance_settings(self, scope: str = 'oko', owner: str = 'global') -> None:
        require_transaction(self.db)
        lock_graph(self.db)
        row = self.db.execute("SELECT value FROM state WHERE key = 'settings-sequence'").fetchone()
        sequence = max(int(row[0]) if row else 0, self.settings_version()) + 1
        self.db.execute(
            "INSERT INTO state VALUES ( 'settings-sequence' , %s ) ON CONFLICT ( key ) DO UPDATE SET value = excluded . value",
            (str(sequence),),
        )
        if scope == 'oko':
            keys = ['settings-version']
        else:
            query = 'SELECT id FROM feeds WHERE ' + ('id = %s' if scope == 'feed' else 'folder_id = %s')
            keys = ['settings-version:' + row[0] for row in self.db.execute(query, (owner,))]
        self.db.executemany(
            'INSERT INTO state VALUES ( %s , %s ) ON CONFLICT ( key ) DO UPDATE SET value = excluded . value',
            [(key, str(sequence)) for key in keys],
        )

    def save_cursor(self, feed: str, cursor: str) -> None:
        self.db.execute('UPDATE feeds SET cursor = %s WHERE id = %s', (cursor, feed))
