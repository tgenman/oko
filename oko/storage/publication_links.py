"""Direct article dependencies; external identities come only from adapters."""

from oko.storage.database import expect_row, Row
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from oko.collection.adapters import ExternalReference
from oko.storage.collection_diagnostics import CollectionDiagnostics
from oko.storage.reading import reading_value, saved_content
from oko.storage import memberships
from oko.storage.reader_status import changed as status_changed

if TYPE_CHECKING:
    from oko.storage.store import Store


@reading_value
def children(store: 'Store', item: str) -> list[Row]:
    from oko.storage.material_read import current

    inputs = current(store.db)
    if inputs is not None and item in inputs.children:
        return inputs.children[item]
    return list(
        store.db.execute(
            f"SELECT i . * , i.feed_id AS reader_feed_id , j . reason_message AS fetch_error FROM publication_links l JOIN publications i ON i . id = l . target_publication_id LEFT JOIN jobs j ON j . kind = 'fetch' AND j . item = i . id WHERE l . source_publication_id = %s ORDER BY l . rowid",
            (item,),
        ).fetchall()
    )


def sync(store: 'Store', item: str, references: tuple[ExternalReference, ...], effects: CollectionDiagnostics) -> bool:
    memberships.lock_graph(store.db)
    owner = expect_row(
        store.db.execute(
            f'SELECT i.*, i.feed_id AS reader_feed_id FROM publications i WHERE i.id = %s', (item,)
        ).fetchone()
    )
    if owner['reader_feed_id'] is None:
        return False
    previous = {
        row['target_publication_id']
        for row in store.db.execute(
            'SELECT target_publication_id FROM publication_links WHERE source_publication_id=%s', (item,)
        )
    }
    targets = []
    for ref in references:
        if (ref.key.platform.value, ref.key.external_id) == (owner['platform'], owner['external_id']):
            continue
        row = store.db.execute(
            'SELECT id,url FROM publications WHERE platform = %s AND external_id = %s',
            (ref.key.platform.value, ref.key.external_id),
        ).fetchone()
        if row is None:
            identity = str(uuid4())
            store.db.execute(
                'INSERT INTO publications ( id , url , platform , external_id , discovered_at ) VALUES ( %s , %s , %s , %s , %s )',
                (identity, ref.url, ref.key.platform.value, ref.key.external_id, store.wall_clock()),
            )
            status_changed(store.db)
            effects.fetch[identity] = False
        else:
            identity = row['id']
            if row['url'] != ref.url:
                raise ValueError('Conflicting linked publication identity')
        targets.append(identity)
    store.db.execute('DELETE FROM publication_links WHERE source_publication_id = %s', (item,))
    store.db.executemany(
        'INSERT INTO publication_links VALUES ( %s , %s ) ON CONFLICT DO NOTHING',
        [(item, target) for target in targets],
    )
    changed = previous != set(targets)
    if changed:
        status_changed(store.db)
    return changed


def feedless(store: 'Store', item: str) -> bool:
    return (
        store.db.execute(
            f'SELECT 1 FROM publications i WHERE i.id = %s AND i.platform IS NOT NULL AND i.feed_id IS NULL', (item,)
        ).fetchone()
        is not None
    )


def text(store: 'Store', item: str) -> str:
    sections = []
    for row in children(store, item):
        if 'blocks' not in row['content']:
            continue
        content = saved_content(row['content'])
        body = '\n\n'.join(
            block['text']
            for block in content.get('blocks', [])
            if block['type'] in ('text', 'quote') and block.get('text')
        )
        if body:
            sections.append('---\n\n# ' + row['title'] + '\n\nИсходник: ' + row['url'] + '\n\n' + body)
    return '\n\n'.join(sections)


def notify_parents(store: 'Store', item: str, *, preserve_cancelled: bool = False) -> None:
    notify_parents_many(store, {item}, preserve_cancelled=preserve_cancelled)


def notify_parents_many(store: 'Store', items: set[str], *, preserve_cancelled: bool = False) -> None:
    if not items:
        return
    memberships.lock_graph(store.db)
    rows = store.db.execute(
        'SELECT DISTINCT source_publication_id FROM publication_links WHERE target_publication_id = ANY(%s)',
        (sorted(items),),
    ).fetchall()
    for row in rows:
        store.processing.reconcile_accepted_item(row[0], preserve_cancelled=preserve_cancelled)
