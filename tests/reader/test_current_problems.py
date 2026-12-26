"""Problems are computed from saved work: nothing repairs or remembers a second copy."""

import json

import psycopg
import pytest
from fastapi.testclient import TestClient

from oko.collection.adapters import AdapterErrorKind, AdapterIssue
from oko.domain.job import TELEGRAM_ONLY, Job
from oko.storage.transaction import transaction
from tests.support.app import create_app
from tests.support.job_claim import claim_job, retry_job
from tests.support.reader import HEADERS
from tests.support.storage import Store
from tests.support.youtube_action import youtube_action

BLOCKS = json.dumps({'blocks': [{'type': 'text', 'role': 'body', 'text': 'partial'}], 'extra': {}})


class Library:
    """One Store with a movable clock and just enough saved rows to describe a cause."""

    def __init__(self, root, url):
        self.root, self.url, self.now = root, url, 1000.0
        self.open()

    def open(self):
        self.store = Store(self.root, lambda _: None, database_url=self.url, wall_clock=lambda: self.now)
        self.db = self.store.db

    def restart(self):
        self.store.db.close()
        self.open()

    def feed(self, identity, kind='rss'):
        with self.db:
            self.db.execute(
                "INSERT INTO feeds(id,identity,title,folder_id,kind,transport,connection,original_urls) VALUES (%s,%s,%s,'default',%s,%s,'connected',ARRAY[]::text[])",
                (identity, identity, identity, kind, kind),
            )

    def publication(self, identity, feed=None, status='ready', content='{}', links=()):
        with self.db:
            self.db.execute(
                "INSERT INTO publications(id,platform,external_id,feed_id,status,content) VALUES (%s,'other_web',%s,%s,%s,%s::jsonb)",
                (identity, identity, feed, status, content),
            )
            for target in links:
                self.db.execute(
                    'INSERT INTO publication_links(source_publication_id,target_publication_id) VALUES (%s,%s)',
                    (identity, target),
                )

    def media(self, identity, publication, key='image:1', status='pending_download'):
        with self.db:
            self.db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,status) VALUES (%s,%s,%s,'x','file',%s)",
                (identity, publication, key, status),
            )

    def job(self, kind, item, status='running', code=None, message=None):
        with self.db:
            row = self.db.execute(
                'INSERT INTO jobs(kind,item,status,generation,reason_code,reason_message,problem_since) VALUES (%s,%s,%s,1,%s,%s,%s) RETURNING id',
                (kind, item, status, code, message, self.now if code else None),
            ).fetchone()
        return Job(row['id'], kind, item, 1)

    def fail(self, job, code, message='failure', kind=AdapterErrorKind.temporary):
        with transaction(self.db):
            self.store.collection_jobs.fail_media(job, AdapterIssue(code, message, kind))

    def rerun(self, job):
        with self.db:
            generation = self.db.execute(
                "UPDATE jobs SET status='running',generation=generation+1 WHERE id=%s RETURNING generation", (job.id,)
            ).fetchone()[0]
        return Job(job.id, job.kind, job.item, generation)

    def problems(self, code=None):
        # A YouTube feed asks for a Codex model by default; only its own test looks at that.
        found = self.store.problems.current(self.now)
        return [p for p in found if (p['code'] != 'codex-choice' if code is None else p['code'] == code)]


@pytest.fixture
def library(tmp_path, postgres_url):
    value = Library(tmp_path, postgres_url)
    try:
        yield value
    finally:
        value.store.db.close()


def materials(problem):
    return {obj['id'] for obj in problem['objects'] if obj['kind'] == 'material'}


@pytest.mark.parametrize('kind', ['fetch', 'download_media', 'filter', 'theses', 'rebuild'])
def test_failed_work_is_a_problem_until_it_succeeds(library, kind):
    library.feed('feed')
    library.publication('article', 'feed')
    library.media('file', 'article')
    job = library.job(kind, 'file' if kind == 'download_media' else 'article')
    assert library.problems() == []

    library.fail(job, 'failure-code', 'Readable reason')
    (problem,) = library.problems()
    assert (problem['code'], problem['reason'], problem['created_at']) == ('failure-code', 'Readable reason', 1000)
    assert problem['operation'] == 'producer:' + kind
    assert materials(problem) == {'article'}
    assert problem['state'] == 'current'

    library.now = 2000
    again = library.rerun(job)
    (retrying,) = library.problems()
    assert (retrying['id'], retrying['state'], retrying['created_at']) == (problem['id'], 'retrying', 1000)

    # The same cause keeps its start; a different cause is a different problem.
    library.fail(again, 'failure-code')
    assert library.problems()[0]['created_at'] == 1000
    library.now = 3000
    library.fail(library.rerun(job), 'another-code')
    (changed,) = library.problems()
    assert changed['id'] != problem['id'] and changed['created_at'] == 3000

    last = library.rerun(job)
    with transaction(library.db):
        library.store.jobs.finish(last)
    assert library.problems() == []
    assert library.db.execute('SELECT problem_since FROM jobs WHERE id=%s', (job.id,)).fetchone()[0] is None


def test_problem_change_belongs_to_the_transaction_of_its_cause(library):
    library.feed('feed')
    library.publication('article', 'feed')
    job = library.job('fetch', 'article')
    with pytest.raises(ValueError, match='rollback'):
        with transaction(library.db):
            retry_job(library.store, job, 1, 'failure', code='failure-code')
            assert library.problems('failure-code')
            raise ValueError('rollback')
    assert library.problems() == []


def test_problem_keeps_its_identity_and_start_after_restart(library):
    library.feed('feed')
    library.publication('article', 'feed')
    library.job('fetch', 'article', 'failed', 'failure-code', 'failure')
    before = library.problems()
    library.now = 5000
    library.restart()
    assert library.problems() == before


@pytest.mark.parametrize('status', ['failed', 'unavailable'])
def test_final_failure_without_a_reason_is_still_visible(library, status):
    library.feed('feed')
    library.publication('article', 'feed')
    library.job('filter', 'article', status)
    (problem,) = library.problems()
    assert problem['code'] == 'work-filter' and materials(problem) == {'article'}


def test_one_cause_in_one_feed_is_one_problem(library):
    for feed in ('a', 'b'):
        library.feed(feed)
    for item, feed in (('a1', 'a'), ('a2', 'a'), ('b1', 'b')):
        library.publication(item, feed)
        library.job('fetch', item, 'failed', 'media_unavailable', 'gone')
    library.job('theses', 'a1', 'failed', 'media_unavailable', 'other operation')
    grouped = {(p['operation'], frozenset(materials(p))) for p in library.problems()}
    assert grouped == {
        ('producer:fetch', frozenset({'a1', 'a2'})),
        ('producer:fetch', frozenset({'b1'})),
        ('producer:theses', frozenset({'a1'})),
    }


def test_missing_processor_is_one_problem_for_all_feeds(library):
    for feed in ('a', 'b'):
        library.feed(feed)
        library.publication('item-' + feed, feed)
        library.job('theses', 'item-' + feed, 'pending', 'processor-config', 'no model')
    (problem,) = library.problems()
    assert problem['code'] == 'processor-config' and materials(problem) == {'item-a', 'item-b'}


def test_linked_article_failure_belongs_to_every_parent(library):
    library.publication('article')
    for feed in ('a', 'b'):
        library.feed(feed)
        library.publication('root-' + feed, feed, links=['article'])
    library.job('fetch', 'article', 'failed', 'failure-code', 'failure')
    assert {frozenset(materials(p)) for p in library.problems()} == {frozenset({'root-a'}), frozenset({'root-b'})}


def test_source_failure_points_to_its_feed(library):
    library.feed('feed')
    retry_job(library.store, library.job('discover', 'feed'), 1, 'unreachable', code='source-connection')
    (problem,) = library.problems()
    assert problem['objects'] == [dict(kind='feed', id='feed')]
    with library.db:
        library.db.execute("UPDATE jobs SET next=0 WHERE kind='discover'")
    claimed = claim_job(library.store, 1, feeds=['feed'])
    assert library.problems()[0]['state'] == 'retrying'
    with transaction(library.db):
        library.store.jobs.finish(claimed)
    assert library.problems() == []


def test_expected_absence_and_settings_are_not_problems(library):
    library.feed('feed')
    library.publication('post', 'feed', 'pending_collection', BLOCKS)
    library.job('fetch', 'post', 'unavailable', TELEGRAM_ONLY, 'only in Telegram')
    library.publication('private', 'feed')
    library.job('theses', 'private', 'pending', 'ai-permission', 'not allowed')
    library.media('captions', 'private', 'youtube:subtitles', 'unavailable')
    library.job('download_media', 'captions', 'done', 'subtitles_absent', 'no captions')
    library.publication('stopped', 'feed')
    library.job('filter', 'stopped', 'cancelled', 'failure-code', 'failure')
    assert library.problems() == []


def test_material_is_incomplete_only_when_nothing_else_explains_it(library):
    library.feed('feed')
    library.publication('article', 'feed', 'pending_collection', BLOCKS)
    job = library.job('fetch', 'article', 'pending')
    assert library.problems() == []

    running = library.rerun(job)
    with transaction(library.db):
        library.store.jobs.finish(running)
    (problem,) = library.problems()
    assert problem['code'] == 'material-incomplete' and materials(problem) == {'article'}

    library.fail(library.rerun(job), 'failure-code')
    assert [p['code'] for p in library.problems()] == ['failure-code']

    with library.db:
        library.db.execute("UPDATE jobs SET status='done',reason_code=NULL,reason_message=NULL")
        library.db.execute("UPDATE publications SET status='ready'")
    assert library.problems() == []


def test_material_waiting_for_a_linked_article_is_not_incomplete(library):
    library.feed('feed')
    library.publication('article')
    library.publication('post', 'feed', 'pending_collection', BLOCKS, links=['article'])
    library.job('fetch', 'post', 'done')
    library.job('fetch', 'article', 'pending')
    assert library.problems() == []


def test_youtube_pause_replaces_the_failures_it_explains(library):
    library.feed('channel', 'youtube')
    library.publication('video', 'channel')
    library.media('captions', 'video', 'youtube:subtitles')
    library.job('download_media', 'captions', 'pending', 'caption-error', 'failure')
    assert [p['code'] for p in library.problems()] == ['caption-error']

    with transaction(library.db):
        youtube_action(library.store, 'blocked', library.now, 900)
    (pause,) = library.problems()
    assert (pause['code'], pause['state'], pause['created_at'], pause['next_at']) == (
        'youtube-admission',
        'retrying',
        1000,
        1900,
    )
    assert materials(pause) == {'video'}

    # A repeated refusal prolongs the same pause.
    library.now = 1500
    with transaction(library.db):
        youtube_action(library.store, 'blocked', library.now, 7200)
    (longer,) = library.problems()
    assert (longer['id'], longer['created_at']) == (pause['id'], 1000) and longer['next_at'] > pause['next_at']

    library.now = longer['next_at'] + 1
    assert [p['code'] for p in library.problems()] == ['caption-error']


def test_ordinary_turn_in_the_youtube_queue_is_not_a_problem(library):
    library.feed('channel', 'youtube')
    library.publication('video', 'channel')
    library.media('captions', 'video', 'youtube:subtitles')
    job = library.job('download_media', 'captions')
    with transaction(library.db):
        youtube_action(library.store, 'start', library.now)
        library.store.queue.defer_captions(job, library.store.clock(), 10, 'waiting')
    assert library.problems() == []
    library.now += 11
    assert [p['code'] for p in library.problems()] == ['work-download_media']


def test_missing_codex_model_follows_settings_without_a_saved_copy(library):
    from oko.application.subscription_service import subscription_service
    from oko.execution import Execution
    from oko.subscriptions.subscriptions import Overrides

    execution = Execution()
    execution._store = library.store
    service = subscription_service(execution)
    with pytest.raises(ValueError, match='rollback'):
        with transaction(library.db):
            service.update_settings('oko', 'global', Overrides(processor='codex', theses=True))
            assert library.problems('codex-choice')
            raise ValueError('rollback')
    assert library.problems() == []
    with transaction(library.db):
        service.update_settings('oko', 'global', Overrides(processor='codex', theses=True))
    assert library.problems('codex-choice')
    with transaction(library.db):
        service.update_settings('oko', 'global', Overrides(theses=False))
    assert library.problems() == []


def test_status_read_writes_nothing_and_revalidates(tmp_path, postgres_url):
    library = Library(tmp_path, postgres_url)
    library.feed('feed')
    library.publication('article', 'feed')
    library.job('fetch', 'article', 'failed', 'article-limit', 'failure')
    library.store.db.close()
    app = create_app(tmp_path, token='test', database_url=postgres_url, api_only=True)
    with TestClient(app, headers=HEADERS) as client, psycopg.connect(postgres_url, autocommit=True) as db:

        def saved():
            return db.execute(
                "SELECT (SELECT max(xmin::text::bigint) FROM jobs),(SELECT value FROM state WHERE key='reader-status-revision')"
            ).fetchone()

        assert client.put('/api/v3/power', json={'enabled': False}).status_code == 200
        before = saved()
        response = client.get('/api/v3/status/details')
        assert response.status_code == 200, response.text
        problems = response.json()['problems']
        assert problems['count'] == 1 and set(problems) == {'current', 'count', 'updated_at'}
        assert problems['current'][0]['recovery'] == [{'kind': 'retry_material', 'material_ids': ['article']}]
        etag = {'If-None-Match': response.headers['etag']}
        assert client.get('/api/v3/status/details', headers=etag).status_code == 304
        assert saved() == before


def test_manual_retry_invalidates_status_and_restarts_the_same_cause(library):
    library.feed('feed')
    library.publication('article', 'feed', 'pending_collection', BLOCKS)
    job = library.job('fetch', 'article', 'failed', 'failure-code', 'failure')
    (old,) = library.problems()
    versions = library.store.read_versions
    before = versions.version('status', 'runtime')
    with transaction(library.db):
        assert library.store.jobs.retry_material('article')
    assert library.problems() == []
    assert versions.version('status', 'runtime')['version'] > before['version']
    library.now = 2000
    library.fail(library.rerun(job), 'failure-code')
    (new,) = library.problems()
    assert new['id'] == old['id']
    assert new['created_at'] == 2000
