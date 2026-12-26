from tests.support.job_claim import claim_job
from tests.support.storage import analyze
from tests.support.collection_acceptance import discovered
from tests.support.source import publication_packet

"""Reproduce synthetic background/scaling and PostgreSQL plan evidence."""
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import json
from fastapi.testclient import TestClient
from tests.support.reading_cost import library, traced_app, tracing
from tests.support.reader import HEADERS
from tests.support.storage import Store, ensure_fixture
from tests.support.postgres_work import scan_rows
from tests.support.source import publication
from tests.support.synthetic_material import material as Material


def archive_evidence():
    output = {}

    def run(db, sql, args=()):
        rows = db.execute(sql, args).fetchall()
        plan = db._db.execute('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) ' + sql, args or None).fetchone()[0][0]['Plan']
        return dict(
            rows=len(rows),
            rows_scanned=scan_rows(plan),
            buffers=plan.get('Shared Hit Blocks', 0) + plan.get('Shared Read Blocks', 0),
            plan=plan,
        )

    with TemporaryDirectory() as d:
        s = Store(Path(d), lambda _: None)
        ensure_fixture(s.db)
        with s.db:
            s.db.executemany(
                "INSERT INTO publications ( id , external_id, platform, published_at ) VALUES ( %s , %s , 'rss', %s )",
                [(f'archive-{n}', f'archive-{n}', n) for n in range(20000)],
            )
            s.db.executemany(
                "UPDATE publications SET feed_id='fixture' WHERE id=%s", [(f'archive-{n}',) for n in range(100)]
            )
            s.db.executemany(
                "INSERT INTO jobs ( kind , item , status ) VALUES ( 'fetch' , %s , 'done' )",
                [(f'archive-{n}',) for n in range(20000)],
            )
            s.db.execute("INSERT INTO initial_history(feed,requested) VALUES ('fixture',20000)")
            s.db.executemany(
                "INSERT INTO history_members ( feed , item ) VALUES ( 'fixture' , %s )",
                [(f'archive-{n}',) for n in range(20000)],
            )
            s.db.execute("INSERT INTO jobs(kind,item) VALUES ('filter','pending')")
            analyze(s.db)
        operations = {
            'unviewed': (
                f'SELECT i.id,i.feed_id AS feed_id FROM publications i WHERE i.feed_id IS NOT NULL ORDER BY i.published_at DESC',
                (),
            ),
            'history_point': ('SELECT * FROM history_members WHERE item=%s', ('archive-100',)),
            'job_point': ('SELECT * FROM jobs WHERE item=%s', ('archive-100',)),
            'pending': ("SELECT id FROM jobs WHERE status='pending' AND next<=%s ORDER BY next,id LIMIT 1", (0,)),
        }
        for name, (sql, args) in operations.items():
            output[name] = run(s.db, sql, args)
        s.db.close()
    with TemporaryDirectory() as d:
        s = Store(Path(d), lambda _: None)
        rows = []
        for n in range(1500):
            body = json.dumps(dict(identity=f'fixture-{n}', title='Synthetic', objects=[], action=None))
            rows.extend(
                [(f'old-{n}', f'fixture-{n}', body, 0, 'failed'), (f'new-{n}', f'fixture-{n}', body, 1, 'failed')]
            )
        with s.db:
            s.db.executemany(
                'INSERT INTO reader_action_results ( id , identity , body , started , result ) VALUES ( %s , %s , %s , %s , %s )',
                rows,
            )
        sql = "SELECT * FROM reader_action_results r WHERE sequence=(SELECT max(sequence) FROM reader_action_results WHERE identity=r.identity) AND result IN ('failed','unknown','pending')"
        output['receipts_indexed'] = run(s.db, sql)
        with s.db:
            s.db._db.execute('DROP INDEX reader_action_identity_sequence')
        output['receipts_without_index'] = run(s.db, sql)
        s.db.close()
    return output


def background_evidence():
    output = {'background': [], 'feeds': []}
    for count in [26, 100]:
        with TemporaryDirectory() as d:
            root = Path(d)
            feeds, items = library(root, [count] * 4)
            s = Store(root, lambda _: None)

            def cost(call):
                queries = []
                s.db.set_trace_callback(queries.append)
                call()
                s.db.set_trace_callback(None)
                return len(queries)

            idle = cost(s.processing.sync)

            def mark_viewed():
                from oko.storage.transaction import transaction

                with transaction(s.db):
                    s.viewed(items[0])

            viewed = cost(mark_viewed)

            with s.db:
                s.db.execute(
                    "UPDATE jobs SET status = 'pending' , next = 0 WHERE kind = 'discover' AND item = %s", (feeds[0],)
                )
            job = claim_job(s, s.clock(), feeds=[feeds[0]])
            assert job and job.kind == 'discover'
            changed = cost(
                lambda: discovered(
                    s,
                    [publication_packet(publication('https://example.org/new', 999, content=Material('New', '')))],
                    '{}',
                    job,
                    feeds[0],
                )
            )
            output['background'].append(
                dict(
                    total=count * 4,
                    idle_processing_sql=idle,
                    viewed_store_sql=viewed,
                    new_publication_transaction_sql=changed,
                )
            )
            s.db.close()
    for count in [4, 20]:
        with TemporaryDirectory() as d:
            root = Path(d)
            _, items = library(root, [5] * count)
            app = traced_app(root)
            with TestClient(app, headers=HEADERS) as c:
                tracing(c, app)
                old = c.get('/api/v3/publication/' + items[0])
                new = c.get('/api/v3/publication/' + items[0])
                output['feeds'].append(
                    dict(
                        feeds=count,
                        old_get_sql=int(old.headers['X-Test-SQL']),
                        publication_get_sql=int(new.headers['X-Test-SQL']),
                    )
                )
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for name, measure in [('archives', archive_evidence), ('background', background_evidence)]:
        data = measure()
        target = args.output / (name + '.json')
        target.write_text(json.dumps(data, indent=2) + '\n')
        print(str(target))
