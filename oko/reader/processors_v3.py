"""Generated processor contracts backed by the existing ReaderApplication owners."""

from fastapi import APIRouter, Depends, FastAPI
from pydantic import ValidationError

from oko.application.reader import ReaderApplication
from oko.processing.config import ProcessorConfig
from oko.processing.execution import CodexSettings
from oko.reader import projection_v3 as project
from oko.reader import snapshots as facts
from oko.reader.generated import models as wire
from oko.reader.http_schemas import SchemaRoute


def register(app: FastAPI, runtime: ReaderApplication) -> None:
    from oko.reader.api_v3 import no_query

    router = APIRouter(route_class=SchemaRoute, dependencies=[Depends(no_query)])
    from oko.reader.api_v3 import ApiError, invalid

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

    @router.get('/api/v3/processors/llamacpp', response_model=wire.LocalProcessorState)
    async def local_state() -> wire.LocalProcessorState:
        with runtime.execution.read_access():
            config = runtime.subscriptions.processor_config()
            return wire.LocalProcessorState(
                configuration=wire.LocalProcessorConfiguration.model_validate(config.model_dump()) if config else None
            )

    @router.put('/api/v3/processors/llamacpp', response_model=wire.LocalProcessorState)
    async def local_save(body: wire.LocalProcessorConfigurationRequest) -> wire.LocalProcessorState:
        try:
            config = ProcessorConfig.model_validate(body.model_dump())
        except ValidationError:
            raise ApiError(422, invalid()) from None
        await runtime.configure_processor(config)
        return wire.LocalProcessorState(
            configuration=wire.LocalProcessorConfiguration.model_validate(config.model_dump())
        )

    @router.post('/api/v3/processors/llamacpp/check', response_model=wire.LocalProcessorCheck)
    async def local_check() -> wire.LocalProcessorCheck:
        value = facts.ProcessorCheck.model_validate(await runtime.check_processor())
        return wire.LocalProcessorCheck(
            locality='local' if value.local else 'remote', model=value.model, models=value.models
        )

    app.include_router(router)
