"""Direct article dependencies; external identities come only from adapters."""

from collections.abc import Callable
from uuid import uuid4

from oko.collection.adapters import ExternalReference
from oko.storage.database import Connection, Row, expect_row
from oko.storage.library.material_read import current
from oko.storage.reader_status import changed as status_changed
from oko.storage.snapshot import reading_value
from oko.storage.transaction import lock_graph
from oko.storage.work.collection_diagnostics import CollectionDiagnostics


@reading_value
def children(db: Connection, item: str) -> list[Row]:
    inputs = current(db)
    if inputs is not None and item in inputs.children:
        return inputs.children[item]
    return list(
        db.execute(
            "SELECT i . * , i.feed_id AS reader_feed_id , j . reason_message AS fetch_error FROM publication_links l JOIN publications i ON i . id = l . target_publication_id LEFT JOIN jobs j ON j . kind = 'fetch' AND j . item = i . id WHERE l . source_publication_id = %s ORDER BY l . rowid",
            (item,),
        ).fetchall()
    )


def sync(
    db: Connection,
    wall_clock: Callable[[], float],
    item: str,
    references: tuple[ExternalReference, ...],
    effects: CollectionDiagnostics,
) -> bool:
    lock_graph(db)
    owner = expect_row(
        db.execute('SELECT i.*, i.feed_id AS reader_feed_id FROM publications i WHERE i.id = %s', (item,)).fetchone()
    )
    if owner['reader_feed_id'] is None:
        return False
    previous = {
        row['target_publication_id']
        for row in db.execute(
            'SELECT target_publication_id FROM publication_links WHERE source_publication_id=%s', (item,)
        )
    }
    targets = []
    for ref in references:
        if (ref.key.platform.value, ref.key.external_id) == (owner['platform'], owner['external_id']):
            continue
        row = db.execute(
            'SELECT id,url FROM publications WHERE platform = %s AND external_id = %s',
            (ref.key.platform.value, ref.key.external_id),
        ).fetchone()
        if row is None:
            identity = str(uuid4())
            db.execute(
                'INSERT INTO publications ( id , url , platform , external_id , discovered_at ) VALUES ( %s , %s , %s , %s , %s )',
                (identity, ref.url, ref.key.platform.value, ref.key.external_id, wall_clock()),
            )
            status_changed(db)
            effects.fetch[identity] = False
        else:
            identity = row['id']
            if row['url'] != ref.url:
                raise ValueError('Conflicting linked publication identity')
        targets.append(identity)
    db.execute('DELETE FROM publication_links WHERE source_publication_id = %s', (item,))
    db.executemany(
        'INSERT INTO publication_links VALUES ( %s , %s ) ON CONFLICT DO NOTHING',
        [(item, target) for target in targets],
    )
    changed = previous != set(targets)
    if changed:
        status_changed(db)
    return changed


def feedless(db: Connection, item: str) -> bool:
    return (
        db.execute(
            'SELECT 1 FROM publications i WHERE i.id = %s AND i.platform IS NOT NULL AND i.feed_id IS NULL', (item,)
        ).fetchone()
        is not None
    )
