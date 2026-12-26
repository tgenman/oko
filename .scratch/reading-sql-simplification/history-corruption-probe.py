from pathlib import Path
from tempfile import TemporaryDirectory
from fastapi.testclient import TestClient
from tests.support.reading_cost import build_library, traced_app, wait_for_recovery
from tests.support.reader import HEADERS

with TemporaryDirectory(prefix='oko-history-corruption-probe-') as directory:
    root=Path(directory)
    feeds,_=build_library(root,[2,1])
    app=traced_app(root)
    with TestClient(app,headers=HEADERS,raise_server_exceptions=False) as client:
        wait_for_recovery(app)
        before={path:client.get(path).status_code for path in ('/api/v3/navigation','/api/v3/status')}
        assert before=={'/api/v3/navigation':200,'/api/v3/status':200},before
        def corrupt():
            store=app.state.host.require_store()
            with store.db:
                cursor=store.db.execute('UPDATE initial_history SET selection=%s WHERE feed=%s', ('{}',feeds[0]))
                assert cursor.rowcount==1,cursor.rowcount
        client.portal.call(corrupt)
        after={path:client.get(path).status_code for path in ('/api/v3/navigation','/api/v3/status')}
        print('before=',before,'after=',after,flush=True)
