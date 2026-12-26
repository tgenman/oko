from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from fastapi.testclient import TestClient
from tests.support.performance_seed import saved_library
from tests.support.reading_cost import traced_app, tracing, wait_for_recovery
from tests.support.reader import HEADERS
from tests.support.library_templates import templates

with TemporaryDirectory(prefix='oko-cards-probe-') as directory:
    root=Path(directory)
    print('Building synthetic fixture...', flush=True)
    seed=saved_library(root,26)
    print('Seed:',seed['materials'],'complete publications in',len(seed['feeds']),'feeds',flush=True)
    app=traced_app(root)
    with TestClient(app,headers=HEADERS) as client:
        wait_for_recovery(app)
        tracing(client,app)
        for limit in (1,40,100):
            response=client.get('/api/v3/cards',params={'limit':limit})
            assert response.status_code==200,response.text
            body=response.json()
            assert len(body['items'])==limit,(limit,len(body['items']))
            queries=list(app.state.last_sql)
            count=Counter(q.lstrip().split(None,1)[0].upper() for q in queries)
            print('200',limit,'cards:',len(queries),'events',dict(count),flush=True)
            assert response.headers.get('etag')
            repeat=client.get('/api/v3/cards',params={'limit':limit},headers={'If-None-Match':response.headers['etag']})
            assert repeat.status_code==304,repeat.text
            queries=list(app.state.last_sql)
            count=Counter(q.lstrip().split(None,1)[0].upper() for q in queries)
            print('304',limit,'cards:',len(queries),'events',dict(count),flush=True)
    templates().close()
