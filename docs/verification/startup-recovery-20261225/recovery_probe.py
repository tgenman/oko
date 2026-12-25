"""Measure startup recovery on a synthetic library comparable to the cloud one.

OKO_TEST_POSTGRES_URL=... PYTHONPATH=. python docs/verification/startup-recovery-20261225/recovery_probe.py ROOT --count 24000
ROOT is created on the first run and reused afterwards. `--stale N` damages N derived
statuses before the run; `--limit N` stops after N materials for a slow baseline.
"""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import time

from oko.processing.config import ProcessorConfig
from oko.storage.processing_batch import reconcile_settings
from oko.storage.transaction import transaction
from oko.subscriptions.subscriptions import AddFeed, Overrides
from tests.support.storage import Store, analyze, retain_database
from tests.support.storage_action import storage_action
from tests.support.subscription_action import subscription_action

FEEDS = 60


def build(root: Path, count: int) -> None:
    store = Store(root, lambda _: None)
    feeds = [subscription_action(store, 'add_feed', AddFeed(url=f'https://fixture.test/feed/{n}', title=f'Synthetic {n}',
        folder=f'Folder {n % 8}', verification='synthetic'))['id'] for n in range(FEEDS)]
    storage_action(store, 'configure_processor', ProcessorConfig(endpoint='http://localhost:9931', model='local:latest', local_execution=True))
    # Disabled summaries leave one blocked theses Job per material, as in the cloud library.
    subscription_action(store, 'update_settings', 'oko', 'global', Overrides(theses=False, prompt_filters='', processor='llamacpp'))
    publications, media, links = [], [], []
    for number in range(count):
        item = hashlib.md5(str(number).encode()).hexdigest()
        blocks = [dict(type='text', role='body', text=f'Publication {number}. ' + 'Синтетический сохранённый текст. ' * (10 + number % 90))]
        status = 'pending_download' if number % 200 == 0 else 'ready'
        for index in range(number % 3):
            identity = f'{item}-{index}'
            blocks.append(dict(type='media', role='image', media_id=identity))
            media.append((identity, item, f'image:{index}', 'image.jpg', 'image/jpeg', 'ready' if index else status))
        linked = number % 20 == 19
        if linked:
            links.append((hashlib.md5(str(number - 1).encode()).hexdigest(), item))
        url = f'https://example.org/{number}'
        publications.append((item, url, url, None if linked else feeds[number % FEEDS], number, number, f'Publication {number}',
                             json.dumps(dict(blocks=blocks)), 'ready', number % 3 == 0))
    with transaction(store.db):
        store.db.executemany("""INSERT INTO publications(id,url,platform,external_id,feed_id,published_at,discovered_at,title,content,status,viewed)
            VALUES (%s,%s,'other_web',%s,%s,%s,%s,%s,%s::jsonb,%s,%s::integer<>0)""", publications)
        store.db.executemany("""INSERT INTO media_files(id,publication_id,resource_key,source_locator,name,mime_type,status) VALUES (%s,%s,%s,'synthetic',%s,%s,%s)""", media)
        store.db.executemany('INSERT INTO publication_links VALUES (%s,%s)', links)
        store.db.execute("INSERT INTO jobs(kind,item,status) SELECT 'fetch',id,'done' FROM publications")
        store.db.execute("INSERT INTO jobs(kind,item,status) SELECT 'download_media',id,CASE WHEN status='ready' THEN 'done' ELSE 'failed' END FROM media_files")
    ids = [row[0] for row in store.db.execute('SELECT id FROM publications ORDER BY id').fetchall()]
    for start in range(0, len(ids), 2000):
        with transaction(store.db):
            reconcile_settings(store, ids[start:start+2000])
    analyze(store.db)
    store.db.close()


def measure(root: Path, limit: int | None, stale: int, detail: bool) -> dict[str, object]:
    started = time.perf_counter()
    store = Store(root, lambda _: None, defer_recovery=True)
    opened = time.perf_counter() - started
    if stale:
        with transaction(store.db):
            store.db.execute("UPDATE publications SET status='pending_filtering' WHERE id IN (SELECT id FROM publications WHERE feed_id IS NOT NULL AND NOT viewed ORDER BY id LIMIT %s)", (stale,))
    costs: dict[str, list[float]] = defaultdict(lambda: [0, 0.])
    execute = store.db._db.execute
    if detail:
        def timed(query, *args, **options):
            before = time.perf_counter()
            try:
                return execute(query, *args, **options)
            finally:
                entry = costs[' '.join(str(query).split())[:150]]
                entry[0] += 1
                entry[1] += time.perf_counter() - before
        store.db._db.execute = timed
    started, cpu, steps, longest = time.perf_counter(), time.process_time(), 0, 0.
    recovering, marks = True, []
    while recovering and (limit is None or steps < limit):
        before = time.perf_counter()
        with transaction(store.db):
            recovering = store.recover_step()
        longest = max(longest, time.perf_counter() - before)
        steps += recovering
        if steps % 100 == 0:
            marks.append(round(time.perf_counter() - started, 1))
    elapsed, cpu = time.perf_counter() - started, time.process_time() - cpu
    store.db._db.execute = execute
    result = dict(open_seconds=round(opened, 2), steps=steps, finished=not recovering, recovery_seconds=round(elapsed, 2),
        reader_cpu_seconds=round(cpu, 2), longest_step_ms=round(longest * 1000, 1), seconds_per_100_steps=marks,
        jobs={f'{row[0]}:{row[1]}': row[2] for row in store.db.execute('SELECT kind,status,count(*) FROM jobs GROUP BY kind,status ORDER BY kind,status').fetchall()},
        statuses={row[0]: row[1] for row in store.db.execute('SELECT status,count(*) FROM publications GROUP BY status ORDER BY status').fetchall()})
    if detail:
        result['sql'] = [dict(seconds=round(cost, 3), calls=calls, query=query)
                         for query, (calls, cost) in sorted(costs.items(), key=lambda entry: -entry[1][1])[:16]]
    store.close_recovery()
    store.db.close()
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--count', type=int, default=24000)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--stale', type=int, default=0)
    parser.add_argument('--detail', action='store_true')
    options = parser.parse_args()
    # The synthetic schema outlives this process so that runs share one library.
    import atexit
    from tests.support import storage
    atexit.unregister(storage.cleanup)
    if not options.root.exists():
        build(options.root, options.count)
        retain_database(options.root)
    print(json.dumps(measure(options.root, options.limit, options.stale, options.detail), ensure_ascii=False, indent=1))
