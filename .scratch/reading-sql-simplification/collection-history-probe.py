from pathlib import Path
from tempfile import TemporaryDirectory
from tests.support.reading_cost import build_library
from tests.support.storage import Store, cleanup
from oko.storage.collection_state import CollectionState

for label, payload in [('missing_fields','{}'),('invalid_json','{broken')]:
    with TemporaryDirectory(prefix='oko-collection-corruption-') as directory:
        root=Path(directory)
        feeds,_=build_library(root,[1,1])
        store=Store(root,lambda _:None)
        try:
            before=CollectionState(store).configuration()
            assert len(before.settings)==2
            assert all(store.subscriptions.history.status(feed) is not None for feed in feeds)
            with store.db:
                changed=store.db.execute('UPDATE initial_history SET selection=%s WHERE feed=%s',(payload,feeds[0]))
                assert changed.rowcount==1
            healthy=store.subscriptions.history.status(feeds[1])
            assert healthy is not None
            try:
                CollectionState(store).configuration()
            except (ValueError,KeyError,TypeError) as error:
                print(label,'healthy_history=readable','configuration=',type(error).__name__,flush=True)
            else:
                raise AssertionError('Expected corrupted selection to fail')
        finally:
            store.db.close()
            cleanup()
