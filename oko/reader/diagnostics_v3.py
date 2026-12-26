"""Masked diagnostics, including explicit acknowledgement of forgotten content."""

from fastapi import APIRouter, Depends, FastAPI

from oko.application.reader import ReaderApplication
from oko.diagnostics import BrowserError, Journal
from oko.reader import snapshots as facts
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute
from oko.reader.projection_v3 import diagnostic


def register(app: FastAPI, runtime: ReaderApplication, journal: Journal) -> None:
    from oko.reader.api_v3 import no_query

    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])

    @router.get('/api/v3/diagnostics', response_model=wire.DiagnosticJournal)
    async def entries() -> wire.DiagnosticJournal:
        with runtime.execution.read_access():
            return wire.DiagnosticJournal(
                groups=[diagnostic(facts.DiagnosticEntry.model_validate(entry)) for entry in journal.entries()],
                persistence_error=journal.persistence_error or None,
            )

    @router.delete('/api/v3/diagnostics', response_model=wire.DiagnosticClearResult)
    async def clear() -> wire.DiagnosticClearResult:
        if journal.clear():
            return wire.DiagnosticClearResult(wire.DiagnosticClearSuccess(state='cleared'))
        return wire.DiagnosticClearResult(
            wire.DiagnosticPersistenceFailure(state='persistence_failure', message=journal.persistence_error)
        )

    @router.post('/api/v3/diagnostics', response_model=wire.DiagnosticReceipt)
    async def report(body: wire.ClientDiagnosticEvent) -> wire.DiagnosticReceipt:
        value = BrowserError.model_validate(body.model_dump(mode='json', exclude_unset=True))
        with runtime.execution.read_access():
            if runtime.has_storage and any(runtime.facts.missing_material(identity) for identity in value.material_ids):
                return wire.DiagnosticReceipt(wire.DiagnosticIgnored(state='ignored', reason='material_missing'))
        group = journal.add(
            value.source,
            value.message,
            value.traceback,
            error_type=value.error_type,
            location=value.location,
            event_id=value.event_id,
            timestamp=value.occurred_at.isoformat() if value.occurred_at else None,
            count=value.count,
            first=value.first_at.isoformat() if value.first_at else None,
            stream_id=value.stream_id,
            sequence=value.sequence,
            material_ids=value.material_ids,
        )
        if journal.persistence_error:
            return wire.DiagnosticReceipt(
                wire.DiagnosticPersistenceFailure(state='persistence_failure', message=journal.persistence_error)
            )
        if not group:
            return wire.DiagnosticReceipt(wire.DiagnosticIgnored(state='ignored', reason='material_missing'))
        entry = next(entry for entry in journal.entries() if entry['id'] == group)
        return wire.DiagnosticReceipt(
            wire.DiagnosticAccepted(state='accepted', entry=diagnostic(facts.DiagnosticEntry.model_validate(entry)))
        )

    app.include_router(router)
