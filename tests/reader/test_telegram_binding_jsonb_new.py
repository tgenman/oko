import psycopg
import pytest
from oko.storage.postgres_migrations import migrate, verify
from oko.storage.postgres_schema import MIGRATIONS


def test_raw_to_native_write_and_rollback(tmp_path, postgres_database_url):
    from tests.support.storage import Store
    from oko.storage.transaction import transaction

    with psycopg.connect(postgres_database_url, autocommit=True) as db:
        migrate(db, MIGRATIONS[:-1])
        db.execute(
            "INSERT INTO telegram_bindings(feed,binding_raw,indexed_role) VALUES ('f',%s,NULL)",
            ('{"future":-0.0}',),
        )
        migrate(db, MIGRATIONS)
        verify(db, MIGRATIONS)
    s = Store(tmp_path, lambda _: None, database_url=postgres_database_url)
    try:
        with pytest.raises(RuntimeError):
            with transaction(s.db):
                s.subscriptions.telegram.put_binding(
                    'f', {'kind': 'web', 'username': 'fixture', 'preview_url': 'https://t.me/s/fixture'}
                )
                raise RuntimeError('rollback')
        row = s.db.execute("SELECT binding FROM telegram_bindings WHERE feed='f'").fetchone()
        assert row[0] == {'future': 0.0}
        with transaction(s.db):
            s.subscriptions.telegram.put_binding(
                'f', {'kind': 'web', 'username': 'fixture', 'preview_url': 'https://t.me/s/fixture'}
            )
        row = s.db.execute("SELECT binding FROM telegram_bindings WHERE feed='f'").fetchone()
        assert tuple(row) == ({'kind': 'web', 'username': 'fixture', 'preview_url': 'https://t.me/s/fixture'},)
    finally:
        s.db.close()
