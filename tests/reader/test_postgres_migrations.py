"""Release migration failures and concurrency on an actual, isolated PostgreSQL."""

import json
from contextlib import contextmanager

import psycopg
import pytest

from oko.storage.postgres_schema import Migration
from oko.storage.postgres_migrations import SchemaMismatch, migrate, verify


@pytest.fixture
def connections(postgres_database_url):
    @contextmanager
    def connect():
        with psycopg.connect(postgres_database_url, autocommit=True) as db:
            yield db

    yield connect


def test_atomic_release_and_restart(connections):
    first = Migration(131, 'library', 'CREATE TABLE library(id text PRIMARY KEY)')
    broken = Migration(132, 'broken', 'CREATE TABLE partial(id text); SELECT missing_column FROM library')
    with connections() as db:
        with pytest.raises(SchemaMismatch, match='not been migrated'):
            verify(db, [first])
        with pytest.raises(psycopg.errors.UndefinedColumn):
            migrate(db, [first, broken])
        assert db.execute(
            "SELECT to_regclass('library'),to_regclass('partial'),to_regclass('oko_schema_migrations')"
        ).fetchone() == (None, None, None)
        migrate(db, [first])
        db.execute("INSERT INTO library VALUES ('saved')")
    with connections() as restarted:
        migrate(restarted, [first])
        verify(restarted, [first])
        assert restarted.execute('SELECT id FROM library').fetchall() == [('saved',)]


def test_incompatible_or_changed_history_is_rejected(connections):
    first = Migration(131, 'library', 'CREATE TABLE library(id text PRIMARY KEY)')
    second = Migration(132, 'title', 'ALTER TABLE library ADD COLUMN title text')
    with connections() as db:
        migrate(db, [first])
        with pytest.raises(SchemaMismatch, match='needs migration'):
            verify(db, [first, second])
        with pytest.raises(SchemaMismatch, match='history'):
            migrate(db, [Migration(131, 'library', first.sql + '; SELECT 1')])
        migrate(db, [first, second])
        with pytest.raises(SchemaMismatch, match='newer'):
            verify(db, [first])
        db.execute('DELETE FROM oko_schema_migrations WHERE version=131')
        with pytest.raises(SchemaMismatch, match='history'):
            migrate(db, [first, second])


def test_second_migration_cannot_enter_locked_release(connections):
    from oko.storage.postgres_migrations import schema_lock_key

    first = Migration(131, 'library', 'CREATE TABLE library(id text PRIMARY KEY)')
    with connections() as owner, connections() as contender:
        key = schema_lock_key(owner)
        owner.execute('SELECT pg_advisory_lock(%s)', (key,))
        try:
            with pytest.raises(RuntimeError, match='another reader or migration'):
                migrate(contender, [first])
            assert contender.execute("SELECT to_regclass('oko_schema_migrations')").fetchone()[0] is None
        finally:
            owner.execute('SELECT pg_advisory_unlock(%s)', (key,))
        migrate(contender, [first])
        verify(contender, [first])


def test_verification_is_read_only_and_migration_requires_idle_owner(connections):
    first = Migration(131, 'library', 'CREATE TABLE library(id text PRIMARY KEY)')
    with connections() as db:
        with pytest.raises(ValueError, match='consecutive'):
            migrate(db, [Migration(132, 'gap', 'SELECT 1')])
        assert db.execute("SELECT to_regclass('oko_schema_migrations')").fetchone()[0] is None
        migrate(db, [first])
        with db.transaction():
            db.execute('SET TRANSACTION READ ONLY')
            verify(db, [first])
            with pytest.raises(ValueError, match='idle autocommit'):
                migrate(db, [first])
        verify(db, [first])


def test_native_library_constraints_and_persistent_job_identity(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS)
        verify(db, MIGRATIONS)
        assert db.execute("SELECT value FROM state WHERE key='work-enabled'").fetchone() == ('false',)
        with db.transaction():
            db.execute(
                "INSERT INTO feeds(id,platform,external_id) VALUES ('first','rss','https://source.test'),('second','rss','https://other.test')"
            )
            db.execute(
                "INSERT INTO publications(id,platform,external_id,published_at) VALUES ('article','rss','https://source.test/article',1792870000.123456)"
            )
            db.execute("UPDATE publications SET feed_id='first' WHERE id='article'")
            db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status,size_bytes) VALUES ('media','article','image','https://media.test/image','image','pending',5000000000)"
            )
            first_job = db.execute("INSERT INTO jobs(kind,item) VALUES ('fetch','article') RETURNING id").fetchone()[0]
        with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
            db.execute(
                "INSERT INTO publications(id,platform,external_id) VALUES ('duplicate','rss','https://source.test/article')"
            )
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
            db.execute("DELETE FROM publications WHERE id='article'")
    with connections() as restarted:
        second_job = restarted.execute(
            "INSERT INTO jobs(kind,item) VALUES ('filter','article') RETURNING id"
        ).fetchone()[0]
        assert second_job > first_job
        assert (
            restarted.execute("SELECT published_at FROM publications WHERE id='article'").fetchone()[0]
            == 1792870000.123456
        )
        assert restarted.execute("SELECT size_bytes FROM media_files WHERE id='media'").fetchone()[0] == 5000000000
        assert restarted.execute("SELECT feed_id FROM publications WHERE id='article'").fetchone()[0] == 'first'


def test_job_execution_settings_rejects_incomplete_snapshots(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS[:6])
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            db.execute("INSERT INTO jobs(kind,item,execution_settings) VALUES ('filter','broken','{}')")


def test_current_schema_has_no_legacy_publication_views(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS)
        names = ('items_read', 'items_by_feed', 'unviewed_items_by_feed', 'reading_memberships')
        assert (
            db.execute(
                'SELECT viewname FROM pg_views WHERE schemaname=current_schema() AND viewname=ANY(%s)', (list(names),)
            ).fetchall()
            == []
        )
        assert db.execute('SELECT viewname FROM pg_views WHERE schemaname=current_schema()').fetchall() == []
        assert (
            db.execute(
                'SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=current_schema() AND NOT t.tgisinternal'
            ).fetchall()
            == []
        )


def test_old_incomplete_ledger_is_not_adopted(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        db.execute(
            'CREATE TABLE oko_schema_migrations (version integer PRIMARY KEY,name text NOT NULL,checksum text NOT NULL,applied_at timestamptz DEFAULT clock_timestamp())'
        )
        db.execute("INSERT INTO oko_schema_migrations(version,name,checksum) VALUES (126,'old','old')")
        with pytest.raises(SchemaMismatch):
            migrate(db, MIGRATIONS)
        assert db.execute('SELECT version FROM oko_schema_migrations').fetchall() == [(126,)]


def test_leftovers_are_removed_without_touching_saved_publications(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    installed = [migration for migration in MIGRATIONS if migration.version <= 131]
    with connections() as db:
        migrate(db, installed)
        db.execute(
            "INSERT INTO feeds(id,identity,title,connection,telegram_account,auto_read) VALUES ('kept','kept','Kept','connected','old',1),('removing','removing','Removing','deleting',NULL,NULL)"
        )
        db.execute(
            "INSERT INTO publications(id,platform,external_id,feed_id,content,viewed) VALUES ('p','rss','p','removing',%s::jsonb,true)",
            (json.dumps({'blocks': [{'type': 'text', 'role': 'body', 'text': 'Saved'}]}),),
        )
        db.execute(
            "INSERT INTO jobs(kind,item,status,reason_message) VALUES ('fetch','p','done',NULL),('delete','p','pending','retry'),('feed-delete','removing','running',NULL),('read','kept','failed','old')"
        )
        for operation in ('producer:delete', 'producer:read', 'producer:fetch'):
            db.execute(
                'INSERT INTO reader_problems(id,identity,origin,body,created) VALUES (%s,%s,%s,%s,1)',
                (operation, operation, 'background', json.dumps({'operation': operation})),
            )
        db.execute("INSERT INTO telegram_read_members(feed,member) VALUES ('kept',1)")
        migrate(db, [migration for migration in MIGRATIONS if migration.version <= 132])
        assert db.execute('SELECT kind,item FROM jobs').fetchall() == [('fetch', 'p')]
        assert db.execute('SELECT id FROM reader_problems').fetchall() == [('producer:fetch',)]
        assert db.execute('SELECT id,deleted,connection FROM feeds ORDER BY id').fetchall() == [
            ('kept', False, 'connected'),
            ('removing', True, 'needs_connection'),
        ]
        assert db.execute(
            "SELECT feed_id,viewed,content->'blocks'->0->>'text' FROM publications WHERE id='p'"
        ).fetchone() == ('removing', True, 'Saved')
        assert db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname=current_schema() AND tablename LIKE 'telegram_%' ORDER BY 1"
        ).fetchall() == [('telegram_bindings',), ('telegram_claim_owners',)]
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            db.execute("INSERT INTO jobs(kind,item) VALUES ('delete','x')")


def test_problem_start_survives_the_removal_of_saved_problems(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, [migration for migration in MIGRATIONS if migration.version <= 132])
        rows = db.execute(
            """INSERT INTO jobs(kind,item,status,reason_code,reason_message,queued_wall) VALUES
            ('fetch','known','failed','x','x',500),('download_media','queued','pending','x',NULL,600),
            ('theses','healthy','done',NULL,NULL,700),('filter','cancelled','cancelled','x','x',800) RETURNING id,item"""
        ).fetchall()
        known = next(identity for identity, item in rows if item == 'known')
        db.execute(
            "INSERT INTO reader_problems(id,identity,origin,body,created) VALUES ('p','p','background',%s,100)",
            (json.dumps({'operation': 'producer:fetch', 'fetch_job_id': str(known)}),),
        )
        db.execute(
            "INSERT INTO reader_problems(id,identity,origin,body,created) VALUES ('pause','youtube:admission','background','{}',80)"
        )
        db.execute("UPDATE youtube_access SET blocked_until=200,youtube_admission_problem_id='pause' WHERE id=1")
        original = dict(db.execute('SELECT key,value FROM state').fetchall())
        db.execute(
            "INSERT INTO state(key,value) VALUES ('fetch-problems-recovered-v2','1'),('subtitle:reservation:x','1')"
        )
        db.execute(
            "INSERT INTO reader_action_results(id,identity,body,started,result) VALUES ('a','a','{}',1,'pending')"
        )
        migrate(db, MIGRATIONS[:6])
        verify(db, MIGRATIONS[:6])
        assert dict(db.execute('SELECT item,problem_since FROM jobs').fetchall()) == {
            'known': 100,
            'queued': 600,
            'healthy': None,
            'cancelled': None,
        }
        assert db.execute('SELECT blocked_since,blocked_until FROM youtube_access').fetchone() == (80, 200)
        assert db.execute("SELECT to_regclass('reader_problems')").fetchone() == (None,)
        assert dict(db.execute('SELECT key,value FROM state').fetchall()) == original
        assert db.execute("SELECT to_regclass('reader_action_results')").fetchone() == (None,)


def test_typed_history_preserves_populated_release_and_rejects_invalid_writes(connections):
    from psycopg.rows import dict_row

    from oko.storage.feeds.history import History
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS[:3])
        db.execute("""INSERT INTO feeds(id,initial_history_expected,initial_history_run)
            SELECT 'feed-'||n,true,'run-'||n FROM generate_series(1,189) n""")
        db.execute("""INSERT INTO initial_history(feed,selection,frozen,paused,scan_complete)
            SELECT id,jsonb_build_object('mode','count','count',5,'date',NULL,'timezone','UTC','since',NULL,
                'run',initial_history_run,'resume',17,'restore_unread',id='feed-1','warnings','[]'::jsonb,
                'discovery_error',NULL,'discovery_retry_at',NULL,'waiting',false)::text,1,0,1 FROM feeds""")
        # Match the release inventory. Physical cleanup removed 806 loaded,
        # 72 incomplete and all 22 viewed publications of completed scans.
        db.execute("""INSERT INTO history_members(feed,item,outcome)
            SELECT 'feed-'||(1+n%189),'post-'||n,CASE WHEN n<=1415 THEN 'loaded'
                WHEN n<=1530 THEN 'incomplete' ELSE 'viewed' END FROM generate_series(1,1552) n""")
        db.execute("""INSERT INTO publications(id,platform,external_id,feed_id,content)
            SELECT 'post-'||n,'rss',n::text,'feed-'||(1+n%189),'{"blocks":[]}'::jsonb
            FROM generate_series(1,1530) n WHERE n<=609 OR n BETWEEN 1416 AND 1458""")
        db.execute("""INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status)
            SELECT 'media-'||id,id,id,id,id,'pending_download' FROM publications
            WHERE external_id::int BETWEEN 1416 AND 1458""")
        db.execute("""UPDATE initial_history SET selection=(selection::jsonb ||
            '{"warnings":["shortfall"],"discovery_error":"retry","discovery_retry_at":1234.5,
              "requests":4,"stop_reason":"archive_end","waiting":true}'::jsonb)::text WHERE feed='feed-1'""")
        db.execute("""INSERT INTO history_deferred_events(feed,item,transitions)
            VALUES ('feed-1','post-189','{}')""")
        with pytest.raises(psycopg.errors.RaiseException, match='deferred'):
            migrate(db, MIGRATIONS[:6])
        assert db.execute('SELECT count(*) FROM history_deferred_events').fetchone() == (1,)
        db.execute('DELETE FROM history_deferred_events')
        db.execute("UPDATE history_members SET outcome='unsupported' WHERE item='post-1'")
        with pytest.raises(psycopg.errors.RaiseException, match='outcome'):
            migrate(db, MIGRATIONS[:6])
        db.execute("UPDATE history_members SET outcome='loaded' WHERE item='post-1'")
        saved = db.execute("SELECT selection FROM initial_history WHERE feed='feed-2'").fetchone()[0]
        for bad in (
            {'mode': 'date'},
            {'mode': None},
            {'date': '2026-12-25'},
            {'since': 12.5},
            {'timezone': 'Europe/Berlin'},
            {'unknown': 1},
            {'count': True},
            {'run': 'other'},
            {'warnings': [{}]},
        ):
            db.execute(
                "UPDATE initial_history SET selection=(%s::jsonb || %s::jsonb)::text WHERE feed='feed-2'",
                (saved, json.dumps(bad)),
            )
            with pytest.raises(psycopg.Error, match='134|warnings'):
                migrate(db, MIGRATIONS[:6])
        db.execute("UPDATE initial_history SET selection=%s WHERE feed='feed-2'", (saved,))
        migrate(db, MIGRATIONS[:6])
        verify(db, MIGRATIONS[:6])
        assert db.execute("""SELECT count(*) FROM initial_history WHERE requested=5 AND resume=17
            AND frozen=1 AND paused=0 AND scan_complete=1""").fetchone() == (189,)
        assert db.execute("""SELECT run,restore_unread,warnings,discovery_error,discovery_retry_at,requests,stop_reason,waiting
            FROM initial_history WHERE feed='feed-1'""").fetchone() == (
            'run-1',
            True,
            ['shortfall'],
            'retry',
            1234.5,
            4,
            'archive_end',
            True,
        )
        assert db.execute('SELECT count(*) FROM history_members').fetchone() == (652,)
        assert db.execute('SELECT count(*) FROM publications').fetchone() == (652,)
        assert db.execute("""SELECT count(*) FROM history_members m JOIN publications p ON p.id=m.item
            WHERE m.feed=p.feed_id""").fetchone() == (652,)
        assert db.execute("""SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema()
            AND ((table_name='initial_history' AND column_name IN ('mode','since','boundary_date','timezone'))
            OR (table_name='history_members' AND column_name NOT IN ('feed','item')))""").fetchone() == (0,)
        # Read progress through the release repository in the same isolated schema.
        with db.cursor(row_factory=dict_row) as cursor:
            histories = History(cursor).statuses(['feed-' + str(n) for n in range(1, 190)])
        assert len(histories) == 189
        assert all(history['state'] == 'done' for history in histories.values())
        assert sum(history['loaded'] for history in histories.values()) == 652
        assert sum(history['incomplete'] for history in histories.values()) == 43
        assert sum(history['viewed'] for history in histories.values()) == 0
        assert sum(history['loaded'] - history['incomplete'] for history in histories.values()) == 609

        for statement in (
            'UPDATE initial_history SET requested=NULL',
            'UPDATE initial_history SET requested=0',
            'UPDATE initial_history SET requested=1.2',
            "UPDATE initial_history SET warnings='{}'",
            "UPDATE initial_history SET warnings='[1]'",
            "UPDATE initial_history SET warnings='[null]'",
            "UPDATE initial_history SET warnings='[[]]'",
            'UPDATE initial_history SET cancelled=true',
            'UPDATE initial_history SET run=NULL',
            "UPDATE initial_history SET discovery_retry_at='NaN'",
            "UPDATE initial_history SET stop_reason='other'",
            'UPDATE initial_history SET paused=2',
            'UPDATE initial_history SET resume=-1',
            'UPDATE initial_history SET requests=-1',
            "UPDATE initial_history SET run=''",
            "INSERT INTO initial_history(feed,requested) VALUES ('missing',2)",
            "INSERT INTO history_members(feed,item) VALUES ('missing','post-1')",
            "INSERT INTO history_members(feed,item) VALUES ('feed-1','missing')",
            "DELETE FROM initial_history WHERE feed='feed-1'",
        ):
            with pytest.raises(psycopg.IntegrityError), db.transaction():
                db.execute(statement)


@pytest.mark.parametrize('frozen,complete', [(0, 0), (1, 0), (0, 1)])
def test_typed_history_rejects_unfinished_or_ownerless_missing_publications_atomically(connections, frozen, complete):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS[:3])
        db.execute("INSERT INTO feeds(id,initial_history_expected) VALUES ('finished',true), ('inflight',true)")
        db.execute("""INSERT INTO initial_history(feed,selection,frozen,scan_complete)
            SELECT id,'{"mode":"count","count":5}',1,1 FROM feeds""")
        db.execute("""INSERT INTO history_members(feed,item,outcome) VALUES
            ('finished','old','viewed'),('inflight','missing','loaded'),('orphan','lost','incomplete')""")
        with pytest.raises(psycopg.errors.RaiseException, match='without its history'):
            migrate(db, MIGRATIONS[:6])
        assert db.execute('SELECT count(*) FROM history_members').fetchone() == (3,)
        db.execute("DELETE FROM history_members WHERE feed='orphan'")
        db.execute("UPDATE initial_history SET frozen=%s,scan_complete=%s WHERE feed='inflight'", (frozen, complete))
        with pytest.raises(psycopg.errors.RaiseException, match='unfinished.*inflight'):
            migrate(db, MIGRATIONS[:6])
        verify(db, MIGRATIONS[:3])
        assert db.execute('SELECT item,outcome FROM history_members ORDER BY item').fetchall() == [
            ('missing', 'loaded'),
            ('old', 'viewed'),
        ]
        assert db.execute('SELECT count(selection) FROM initial_history').fetchone() == (2,)


def test_release_135_drops_only_reader_action_results(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    releases = tuple(m for m in MIGRATIONS if m.version <= 135)
    with connections() as db:
        migrate(db, releases[:-1])
        db.execute("INSERT INTO feeds(id) VALUES ('saved')")
        db.execute(
            "INSERT INTO publications(id,platform,external_id,feed_id,content,viewed) VALUES ('sample','rss','sample','saved','{}',true)"
        )
        db.execute("INSERT INTO jobs(kind,item,status) VALUES ('fetch','sample','pending')")
        db.execute(
            "INSERT INTO reader_action_results(id,identity,body,started,result) SELECT result,result,'{}',1,result FROM unnest(ARRAY['pending','failed','succeeded','unknown','abandoned']) AS result"
        )
        # An unexpected dependent view must block DROP without taking working data with it.
        db.execute('CREATE VIEW dependent_read AS SELECT id FROM reader_action_results')
        with pytest.raises(psycopg.errors.DependentObjectsStillExist):
            migrate(db, releases)
        verify(db, releases[:-1])
        assert db.execute('SELECT count(*) FROM dependent_read').fetchone() == (5,)
        db.execute('DROP VIEW dependent_read')
        migrate(db, releases)
        verify(db, releases)
        assert db.execute("SELECT id,feed_id,viewed FROM publications WHERE id='sample'").fetchone() == (
            'sample',
            'saved',
            True,
        )
        assert db.execute("SELECT item,status FROM jobs WHERE item='sample'").fetchall() == [('sample', 'pending')]
        assert db.execute('SELECT id FROM feeds').fetchall() == [('saved',)]
        assert db.execute(
            "SELECT to_regclass('reader_action_results'),to_regclass('reader_action_results_sequence_seq')"
        ).fetchone() == (None, None)


def test_release_136_preserves_results_and_codex_retries(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS[:5])
        db.execute("INSERT INTO feeds(id) VALUES ('saved')")
        db.execute("""INSERT INTO settings(field,value) VALUES ('processor','"codex"'),('theses','true')""")
        db.execute("""INSERT INTO state(key,value) VALUES ('processor:llamacpp','old'),('processor:codex','saved')""")
        db.execute("""INSERT INTO publications(id,platform,external_id,feed_id,content,processing_metadata)
            VALUES ('sample','rss','sample','saved','{"blocks":[]}', '{"summary":{"input_hash":"ready","model":"old"}}')""")
        db.execute("""INSERT INTO jobs(kind,item,status,input_snapshot,execution_settings)
            VALUES ('filter','sample','done','{"input_hash":"ready","rules":{"processor":"llamacpp","theses":true},"public_processor":false,"public_ai":false}',
                    '{"generation":1,"parameters":{"processor":"llamacpp","model":"old"}}'),
                   ('theses','sample','pending','{"input_hash":"next","public_ai":true}',
                    '{"generation":2,"parameters":{"processor":"codex","model":"saved","fast":true,"reasoning_effort":"low"}}')""")
        before = db.execute('SELECT to_jsonb(p) FROM publications p').fetchall()
        migrate(db, MIGRATIONS[:6])
        assert db.execute(
            'SELECT kind,status,input_snapshot,execution_settings FROM jobs ORDER BY kind'
        ).fetchall() == [
            ('filter', 'done', {'input_hash': 'ready', 'rules': {'theses': True}, 'public_ai': False}, None),
            (
                'theses',
                'pending',
                {'input_hash': 'next', 'public_ai': True},
                {'generation': 2, 'parameters': {'model': 'saved', 'fast': True, 'reasoning_effort': 'low'}},
            ),
        ]
        db.execute("""UPDATE jobs SET payload='{"input_revision":"saved"}'""")
        migrate(db, MIGRATIONS)
        verify(db, MIGRATIONS)
        assert db.execute('SELECT to_jsonb(p) FROM publications p').fetchall() == before
        assert db.execute('SELECT field,value FROM settings').fetchall() == [('theses', True)]
        assert db.execute("SELECT key,value FROM state WHERE key LIKE 'processor:%%'").fetchall() == [
            ('processor:codex', 'saved')
        ]
        assert db.execute('SELECT kind,status FROM jobs ORDER BY kind').fetchall() == [
            ('filter', 'done'),
            ('theses', 'pending'),
        ]


def test_release_137_removes_only_idle_jobs(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS[:6])
        db.execute("""INSERT INTO feeds(id,kind,transport,original_urls,title,identity,public_ai)
            SELECT 'f'||n,'rss','rss',ARRAY['https://example.test/'||n],'Feed','feed'||n,1 FROM generate_series(1,189) n;
            INSERT INTO settings(field,value) VALUES ('theses','false'),('prompt_filters','""');
            INSERT INTO publications(id,platform,external_id,feed_id,content,status)
            SELECT 'p'||n,'rss','p'||n,'f1','{"blocks":[{"type":"text","role":"body","text":"Saved"}]}','ready'
            FROM generate_series(1,20683) n;
            INSERT INTO initial_history(feed,requested) VALUES ('f1',20);
            INSERT INTO history_members(feed,item) VALUES ('f1','p1');
            INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status,storage_key)
            SELECT 'm'||n,'p'||n,'image','local','image','ready','file'||n FROM generate_series(1,20408) n;
            INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status)
            VALUES ('pending','p1','other','local','file','pending_download');
            INSERT INTO jobs(kind,item,status,payload,input_snapshot)
            SELECT 'theses',id,'blocked','{"input_revision":"rev"}','{"input_hash":"hash"}' FROM publications;
            INSERT INTO jobs(kind,item,status)
            SELECT 'theses','removed'||n,'cancelled' FROM generate_series(1,1809) n
            UNION ALL SELECT 'fetch','removed'||n,'cancelled' FROM generate_series(1,467) n
            UNION ALL SELECT 'fetch','p'||n,'done' FROM generate_series(1,690) n
            UNION ALL SELECT 'download_media','m'||n,'done' FROM generate_series(1,35838) n
            UNION ALL SELECT 'download_media','removed'||n,'cancelled' FROM generate_series(1,58) n
            UNION ALL SELECT 'download_media','pending','pending'
            UNION ALL SELECT 'discover',id,CASE WHEN id='f1' THEN 'pending' ELSE 'done' END FROM feeds;
            INSERT INTO jobs(kind,item,status,reason_code,reason_message)
            SELECT 'fetch','p'||n,'unavailable','source-error','unavailable' FROM generate_series(691,969) n;
            INSERT INTO jobs(kind,item,status,payload)
            SELECT 'fetch','p'||n,'done','{"historical_external_media_reason":"old"}' FROM generate_series(970,998) n;
            """)
        assert db.execute('SELECT count(*) FROM jobs').fetchone() == (60043,)
        before = db.execute("""SELECT id,kind,item,status,generation,reason_message FROM jobs
            WHERE status IN ('unavailable','pending') OR kind='discover' ORDER BY id""").fetchall()
        migrate(db, MIGRATIONS)
        verify(db, MIGRATIONS)
        assert (
            db.execute('SELECT id,kind,item,status,generation,reason_message FROM jobs ORDER BY id').fetchall()
            == before
        )
        assert (
            db.execute("""SELECT (SELECT count(*) FROM publications),(SELECT count(*) FROM media_files),
            (SELECT count(*) FROM feeds),(SELECT count(*) FROM history_members),(SELECT count(*) FROM settings)""").fetchone()
            == (20683, 20409, 189, 1, 2)
        )
        db.execute("INSERT INTO jobs(kind,item) VALUES ('fetch','p20683')")
        db.execute("DELETE FROM publications WHERE id='p20683'")
        assert db.execute("SELECT 1 FROM jobs WHERE item='p20683'").fetchone() is None


def test_release_137_rejects_unowned_work_and_missing_revision(connections):
    from oko.storage.postgres_schema import MIGRATIONS

    with connections() as db:
        migrate(db, MIGRATIONS[:6])
        db.execute("INSERT INTO jobs(kind,item) VALUES ('download_media','missing')")
        with pytest.raises(psycopg.Error, match='without media file'):
            migrate(db, MIGRATIONS)
        verify(db, MIGRATIONS[:6])
        db.execute('DELETE FROM jobs')
        db.execute("INSERT INTO publications(id,platform,external_id) VALUES ('p','rss','p')")
        db.execute("""INSERT INTO jobs(kind,item,input_snapshot) VALUES ('filter','p','{"input_hash":"x"}')""")
        with pytest.raises(psycopg.errors.CheckViolation, match='jobs_processing_revision'):
            migrate(db, MIGRATIONS)
        verify(db, MIGRATIONS[:6])
