"""Generated processor contracts backed by the existing ReaderApplication owners."""

from fastapi import APIRouter, Depends, FastAPI

from oko.application.reader import ReaderApplication
from oko.processing.execution import CodexSettings
from oko.reader import projection_v3 as project
from oko.reader import snapshots as facts
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    from oko.reader.api_v3 import no_query

    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])

    @router.get('/api/v3/processors/codex', response_model=wire.CodexProcessorState)
    async def state() -> wire.CodexProcessorState:
        with runtime.execution.read_access():
            return project.codex(facts.CodexState.model_validate(runtime.codex_status()))

    @router.get('/api/v3/processors/codex/models', response_model=wire.CodexModelCatalog)
    async def models() -> wire.CodexModelCatalog:
        result = await runtime.codex_models()
        return wire.CodexModelCatalog.model_validate({'models': result})

    @router.put('/api/v3/processors/codex', response_model=wire.CodexProcessorState)
    async def save(body: wire.CodexConfigurationRequest) -> wire.CodexProcessorState:
        value = CodexSettings.model_validate(body.model_dump())
        await runtime.configure_codex(value)
        with runtime.execution.read_access():
            return project.codex(facts.CodexState.model_validate(runtime.codex_status()))

    @router.post('/api/v3/processors/codex/check', response_model=wire.CodexAvailability)
    async def check() -> wire.CodexAvailability:
        await runtime.check_codex()
        with runtime.execution.read_access():
            return project.codex(facts.CodexState.model_validate(runtime.codex_status())).availability

    app.include_router(router)
