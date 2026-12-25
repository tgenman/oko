from oko.storage.database import INTEGRITY_ERRORS
from oko.storage.database import expect_row, Connection, Row
from oko.storage.reading import reading_value
from oko.storage.settings_repository import SettingsRepository
from oko.storage.source_configuration import changed as source_changed
from oko.storage.reader_status import changed as status_changed
from oko.storage.feed_facts import feed_facts, READER_FEED_COLUMNS
import json
import re
import secrets
from uuid import uuid4
from oko.storage.transaction import begin_write
from oko.storage import memberships
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from oko.subscriptions.history import History, InvalidHistory, InvalidHistoryError
from oko.subscriptions.telegram import TelegramAccess
from oko.subscriptions.details import FeedDetails
from oko.subscriptions.subscriptions import (
    AddFeed,
    Overrides,
    FeedPatch,
    key,
    identify,
    FolderConflict,
    DEFAULT_FEED_REFRESH_MINUTES,
    DEFAULTS,
)


class SubscriptionRepository:
    def __init__(
        self,
        db: Connection,
        fault: Callable[[str], None] = lambda _: None,
        *,
        wall_clock: Callable[[], float] = time.time,
        restore_discovery: Callable[[str], None],
    ) -> None:
        self._feed_batch: dict[str, dict[str, Any]] | None = None
        self.db = db
        self.restore_discovery = restore_discovery
        self.history = History(db)

        self.settings = SettingsRepository(db)
        self.details = FeedDetails(db, wall_clock)
        self.telegram = TelegramAccess(db, lambda feed: self.details.record(feed, 'modified'), wall_clock=wall_clock)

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
        if not self.db.transaction_depth:
            raise RuntimeError('Subscription changes require an owning transaction')
        begin_write(self.db)
        self.check_owner('folder', identity)
        try:
            self.db.execute('UPDATE folders SET title = %s WHERE id = %s', (title.strip(), identity))
        except INTEGRITY_ERRORS:
            raise FolderConflict('folder_name_conflict', 'A folder with this name already exists.') from None
        return next(folder for folder in self.folders() if folder['id'] == identity)

    def remove_folder(self, identity: str) -> None:
        if not self.db.transaction_depth:
            raise RuntimeError('Subscription changes require an owning transaction')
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
    def _history_feed(feed: dict[str, Any], history: dict[str, Any] | InvalidHistory | None) -> dict[str, Any]:
        if isinstance(history, InvalidHistory):
            return dict(feed, initial_history=None, initial_history_invalid=True)
        return dict(feed, initial_history=history)

    @staticmethod
    def _feed_base(row: Row) -> dict[str, Any]:
        feed = feed_facts(row)
        if row['avatar_digest']:
            feed['avatar_url'] = '/api/v3/feeds/' + feed['id'] + '/avatar/' + row['avatar_digest']
        return feed

    def add_feed(self, body: AddFeed) -> dict[str, Any]:
        if not self.db.transaction_depth:
            raise RuntimeError('Subscription changes require an owning transaction')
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
        from oko.storage import memberships

        memberships.lock_graph(self.db)
        folder = self.ensure_folder(body.folder)
        self.db.execute(
            'INSERT INTO feeds ( id , identity , title , kind , folder_id , original_urls , connection , transport , public_ai ) VALUES ( %s , %s , %s , %s , %s , %s , %s , %s , %s )',
            (identity_id, identity, title, kind, folder, [body.url], connection, kind, kind == 'youtube'),
        )
        marker = getattr(self.db, 'youtube_admission_feed_mark', None)
        if marker is not None and kind == 'youtube':
            marker(identity_id)
        source_changed(self.db)
        self.details.created(identity_id)
        self.history.configure(identity_id, body.initial_history)
        return self.feeds_with_history(identity_id)[0]

    def restore_feed(self, identity: str, folder: str, history: Any) -> dict[str, Any]:
        memberships.lock_graph(self.db)
        folder_id = self.ensure_folder(folder)
        if not self.db.execute(
            'UPDATE feeds SET deleted=false,folder_id=%s WHERE id=%s AND deleted', (folder_id, identity)
        ).rowcount:
            raise ValueError('Фид уже восстановлен')
        self.history.start(identity, history, restore=True)
        self.db.execute(
            "UPDATE initial_history SET selection=jsonb_set(selection::jsonb,'{restore_unread}','true'::jsonb)::text WHERE feed=%s",
            (identity,),
        )
        self.restore_discovery(identity)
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

    def resume_history(self, feed: str) -> bool:
        if not self.db.transaction_depth:
            raise RuntimeError('History changes require an owning transaction')
        memberships.lock_graph(self.db)
        try:
            history = self.history.status(feed)
        except InvalidHistoryError:
            return False
        if history and not history.get('cancelled'):
            self.history.pause(feed, False)
        return True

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
        if not self.db.transaction_depth:
            raise RuntimeError('Subscription changes require an owning transaction')
        self.check_owner(scope, owner)
        self.validate_retry_settings(patch.model_dump(exclude_unset=True))
        if patch.model_fields_set & {'filter_enabled', 'prompt_filters', 'theses', 'prompt_theses', 'processor'}:
            memberships.lock_graph(self.db)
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
        if not self.db.transaction_depth:
            raise RuntimeError('Subscription changes require an owning transaction')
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
            if feed['connection'] == 'deleting':
                raise ValueError('The feed is being deleted.')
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
            memberships.lock_graph(self.db)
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
            'initial_days',
            'public_ai',
            'read_history',
            'auto_read',
            'telegram_peer',
            'telegram_account',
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
