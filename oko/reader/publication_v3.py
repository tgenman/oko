"""Unified publication projection and HTTP conditional delivery."""

import hashlib

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from oko.application.reader import ReaderApplication
from oko.reader import projection_v3 as project
from oko.reader.api_v3 import no_query
from oko.reader.generated import models as wire
from oko.reader.reading_v3 import identity, missing
from oko.storage.snapshot import reading_snapshot


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    @app.get('/api/v3/publication/{item}', dependencies=[Depends(no_query)])
    async def publication(item: str, request: Request) -> Response:
        with runtime.execution.read_access():
            identity(item)
            storage = runtime.versions.identity
            expected = request.headers.get('X-Oko-Storage-Id')
            if expected is not None and expected != storage:
                return JSONResponse(
                    dict(
                        code='storage_changed',
                        message='Сменилось хранилище',
                        details=None,
                        diagnostic_id=None,
                    ),
                    status_code=409,
                )
            with runtime.snapshot(), reading_snapshot(), runtime.facts.inputs({item}):
                current = runtime.facts
                row = current.item(item)
                if row is None or row['feed_id'] is None or not runtime.subscriptions.feeds(row['feed_id']):
                    raise missing()
                body = dict(
                    id=row['id'],
                    title=row['title'] or '',
                    feed_id=row['feed_id'],
                    published_at=project.timestamp(row['published_at']).root
                    if row['published_at'] is not None
                    else None,
                    source_url=row['url'],
                    **current.unified_publication(item),
                )
            body = wire.PublicationResponse.model_validate(body).model_dump(mode='json')
            response = JSONResponse(body)
            etag = '"' + hashlib.sha256(storage.encode() + b'\0' + response.body).hexdigest() + '"'
            if request.headers.get('if-none-match') == etag:
                return Response(status_code=304, headers={'ETag': etag})
            response.headers['ETag'] = etag
            return response
