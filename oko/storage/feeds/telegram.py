"""Durable Telegram bindings, verified profiles and source claim ownership.

All mutations run on the existing Subscriptions PostgreSQL connection under shared
admission. No network, credentials, SDK or file deletion belongs here.
"""

import base64
import binascii
import hashlib
import json
import math
from typing import Any

from oko.storage.database import Database, expect_row
from oko.storage.feeds.source_configuration import changed as source_changed
from oko.storage.reader_status import changed as status_changed
from oko.storage.snapshot import reading_value
from oko.storage.transaction import begin_write
from oko.subscriptions.telegram import TelegramConflict


class TelegramAccess:
    def __init__(self, db: Database) -> None:
        self.db = db

    def bindings(self, feeds: list[str] | None = None) -> dict[str, dict[str, Any]]:
        return self._bindings(tuple(sorted(set(feeds))) if feeds is not None else None)

    @reading_value
    def _bindings(self, feeds: tuple[str, ...] | None) -> dict[str, dict[str, Any]]:
        query = 'SELECT feed,binding,binding_raw FROM telegram_bindings'
        params: tuple[list[str], ...] = ()
        if feeds is not None:
            query += ' WHERE feed = ANY(%s)'
            params = (list(feeds),)
        return {
            row['feed']: json.loads(row['binding_raw']) if row['binding_raw'] is not None else row['binding']
            for row in self.db.execute(query, params)
        }

    @reading_value
    def binding(self, feed: str) -> dict[str, Any] | None:
        row = self.db.execute('SELECT binding,binding_raw FROM telegram_bindings WHERE feed = %s', (feed,)).fetchone()
        return (json.loads(row[1]) if row[1] is not None else row[0]) if row else None

    def put_binding(self, feed: str, binding: dict[str, Any]) -> None:
        encoded = json.dumps(binding)

        def same(left: Any, right: Any) -> bool:
            if type(left) is not type(right):
                return False
            if isinstance(left, float):
                return left == right and (left != 0 or math.copysign(1, left) == math.copysign(1, right))
            if isinstance(left, list):
                return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right))
            if isinstance(left, dict):
                return left.keys() == right.keys() and all(same(value, right[key]) for key, value in left.items())
            return bool(left == right)

        try:
            before = json.loads(encoded)
            pending = [(before, 0)]
            deep = False
            while pending:
                value, depth = pending.pop()
                if depth >= 900:
                    deep = True
                    break
                if isinstance(value, dict):
                    pending.extend((part, depth + 1) for part in value.values())
                elif isinstance(value, list):
                    pending.extend((part, depth + 1) for part in value)
            valid = (
                not deep
                and expect_row(self.db.execute("SELECT pg_input_is_valid(%s,'jsonb')", (encoded,)).fetchone())[0]
            )
            after = expect_row(self.db.execute('SELECT %s::jsonb', (encoded,)).fetchone())[0] if valid else None
            raw = None if valid and same(before, after) else encoded
        except (RecursionError, ValueError):
            raw = encoded
        native = encoded if raw is None else None
        changed = self.db.execute(
            """INSERT INTO telegram_bindings (feed,binding,binding_raw,indexed_role) VALUES (%s,%s::jsonb,%s,%s)
            ON CONFLICT(feed) DO UPDATE SET binding=excluded.binding,binding_raw=excluded.binding_raw,indexed_role=excluded.indexed_role
            WHERE telegram_bindings.binding::text IS DISTINCT FROM excluded.binding::text OR telegram_bindings.binding_raw IS DISTINCT FROM excluded.binding_raw OR telegram_bindings.indexed_role IS DISTINCT FROM excluded.indexed_role""",
            (feed, native, raw, binding.get('role')),
        ).rowcount
        if changed:
            source_changed(self.db)

    def claims(self, info: dict[str, Any]) -> list[tuple[str, str]]:
        result = [('peer', str(info['peer']))] if info.get('peer') is not None else []
        for name in [info.get('username'), *info.get('usernames', [])]:
            if name:
                result.append(('username', str(name).lstrip('@').lower()))
        return list(dict.fromkeys(result))

    def owners(self, claims: list[tuple[str, str]], *, active_only: bool = False) -> list[str]:
        active = ' AND NOT f.deleted' if active_only else ''
        return sorted(
            {
                row[0]
                for kind, value in claims
                for row in self.db.execute(
                    'SELECT c.feed FROM telegram_claim_owners c JOIN feeds f ON f.id=c.feed WHERE c.kind=%s AND c.value=%s'
                    + active,
                    (kind, value),
                )
            }
        )

    def claim(self, feed: str, claim: tuple[str, str], evidence: str) -> None:
        self.db.execute(
            'INSERT INTO telegram_claim_owners VALUES ( %s , %s , %s , %s ) ON CONFLICT DO NOTHING',
            (*claim, feed, evidence),
        )

    def conflicts(self, claims: list[tuple[str, str]], peer: int | None = None) -> list[str]:
        owners = self.owners(claims)
        if peer is not None:
            for feed in owners:
                row = self.db.execute('SELECT telegram_peer FROM feeds WHERE id = %s', (feed,)).fetchone()
                if row and row[0] and row[0] != peer:
                    raise TelegramConflict(
                        'source_identity_conflict', dict(feed_id=feed), 'Сохранённый username принадлежит другому peer'
                    )
        return owners

    def duplicates(self, feeds: list[str]) -> dict[str, Any]:
        return dict(
            existing_feeds=[
                dict(
                    feed_id=feed,
                    title=expect_row(self.db.execute('SELECT title FROM feeds WHERE id = %s', (feed,)).fetchone())[0],
                    access=self.binding(feed),
                )
                for feed in feeds
            ]
        )

    def change_access(self, feed: str, binding: dict[str, Any], info: dict[str, Any]) -> None:
        """Apply verified channel access inside Runtime's acceptance transaction."""
        row = expect_row(
            self.db.execute(
                'SELECT kind,transport,connection,telegram_peer FROM feeds WHERE id = %s',
                (feed,),
            ).fetchone()
        )
        previous = self.binding(feed)
        if row['kind'] != 'telegram' or row['transport'] == 'rss' or not previous:
            raise TelegramConflict('access_immutable', dict(feed_id=feed), 'Способ доступа этого фида изменить нельзя')
        known_peer = row['telegram_peer']
        if known_peer is not None and info.get('peer') != known_peer:
            raise TelegramConflict(
                'source_identity_conflict', dict(feed_id=feed), 'Не подтверждён прежний канал Telegram'
            )
        if info.get('kind') not in (None, 'channel'):
            raise TelegramConflict(
                'access_immutable', dict(feed_id=feed), 'Смена доступа поддерживается только для каналов'
            )
        aliases = {name.lower() for name in [info.get('username'), *info.get('usernames', [])] if isinstance(name, str)}
        if previous['kind'] == 'web' and previous['username'].lower() not in aliases:
            raise TelegramConflict(
                'source_identity_conflict', dict(feed_id=feed), 'Username прежнего фида не подтверждён клиентом'
            )
        owners = [owner for owner in self.conflicts(self.claims(info), info.get('peer')) if owner != feed]
        if owners:
            raise TelegramConflict(
                'source_identity_conflict', dict(feed_id=feed), 'Внешний ключ уже принадлежит другому фиду'
            )
        self.put_binding(feed, binding)
        self.db.execute(
            "UPDATE feeds SET telegram_peer = %s , telegram_username = %s , transport = NULL , connection = 'connected' , config = %s::jsonb , cursor = '' WHERE id = %s",
            (
                info.get('peer', known_peer),
                info.get('username'),
                json.dumps(dict(source_kind=info.get('kind', 'channel'))),
                feed,
            ),
        )
        source_changed(self.db)
        self.save_metadata(feed, info)
        for claim in self.claims(info):
            self.claim(feed, claim, 'explicit access change')

    def refresh(self, feed: str, info: dict[str, Any]) -> None:
        claims = self.claims(info)
        with self.db:
            begin_write(self.db)
            self.conflicts(claims, info.get('peer'))
            for claim in claims:
                owners = self.owners([claim])
                if owners and feed not in owners:
                    raise TelegramConflict(
                        'source_identity_conflict', dict(feed_id=feed), 'Новый alias уже занят другим фидом'
                    )
            for claim in claims:
                self.claim(feed, claim, 'public metadata refresh')
            self.save_metadata(feed, info)

    def save_metadata(self, feed: str, info: dict[str, Any]) -> None:
        if info.get('kind') in ('group', 'supergroup') or info.get('forum', False):
            raise TelegramConflict(
                'source_connection_invalid',
                dict(reason='unsupported_group'),
                'Группы Telegram пока не поддерживаются; подключите канал',
                400,
            )
        if info.get('kind') == 'channel':
            row = self.db.execute('SELECT config::text AS config FROM feeds WHERE id = %s', (feed,)).fetchone()
            if row:
                config = json.loads(row[0])
                config['source_kind'] = info['kind']
                self.db.execute('UPDATE feeds SET config = %s::jsonb WHERE id = %s', (json.dumps(config), feed))
        if 'avatar' not in info:
            return
        if info['avatar'] is None:
            self._set_avatar(feed, None, None, None)
            return
        try:
            encoded = info['avatar']
            if not isinstance(encoded, str) or len(encoded) > 180000:
                return
            image = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            return
        mime = (
            'image/jpeg'
            if image.startswith(b'\xff\xd8\xff')
            else 'image/png'
            if image.startswith(b'\x89PNG\r\n\x1a\n')
            else 'image/webp'
            if image[:4] == b'RIFF' and image[8:12] == b'WEBP'
            else None
        )
        if not mime or len(image) > 128 * 1024:
            return
        self._set_avatar(feed, image, mime, hashlib.sha256(image).hexdigest())

    def _set_avatar(self, feed: str, image: bytes | None, mime: str | None, digest: str | None) -> None:
        changed = self.db.execute(
            'UPDATE feeds SET avatar_image=%s, avatar_mime=%s, avatar_digest=%s WHERE id=%s AND avatar_digest IS DISTINCT FROM %s',
            (image, mime, digest, feed, digest),
        ).rowcount
        if changed:
            status_changed(self.db)

    def release(self, feed: str) -> None:
        self._set_avatar(feed, None, None, None)
        self.db.execute('DELETE FROM telegram_claim_owners WHERE feed = %s', (feed,))
        if self.db.execute('DELETE FROM telegram_bindings WHERE feed = %s', (feed,)).rowcount:
            source_changed(self.db)
