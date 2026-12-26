# Generated from api/openapi.yaml; do not edit.
from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)
from pydantic.experimental.missing_sentinel import MISSING

from oko.reader.wire import TimestampValue as datetime
from oko.reader.wire import UriValue as AnyUrl
from oko.reader.wire import WireModel, boolean_constant, integer_constant


class Acknowledgement(WireModel):
    model_config = ConfigDict(extra="forbid")
    ok: Annotated[Literal[True], BeforeValidator(boolean_constant)]


class AllCollectionTarget(WireModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["all"]


class BrowserSessionRevoked(WireModel):
    model_config = ConfigDict(extra="forbid")
    revoked: Annotated[Literal[True], BeforeValidator(boolean_constant)]


class CodexChoice(WireModel):
    model_config = ConfigDict(extra="forbid")
    fast: StrictBool = Field(..., title="Fast")
    model: StrictStr = Field(
        ...,
        max_length=200,
        min_length=1,
        pattern="^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$",
        title="Model",
    )
    reasoning_effort: StrictStr = Field(
        ..., max_length=30, min_length=1, pattern="^[a-z_]+$", title="Reasoning Effort"
    )


class CodexChoiceRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    fast: StrictBool = Field(default=False, title="Fast")
    model: StrictStr = Field(
        ...,
        max_length=200,
        min_length=1,
        pattern="^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$",
        title="Model",
    )
    reasoning_effort: StrictStr = Field(
        ..., max_length=30, min_length=1, pattern="^[a-z_]+$", title="Reasoning Effort"
    )


class CodexConfiguration(WireModel):
    model_config = ConfigDict(extra="forbid")
    filter: CodexChoice
    theses: CodexChoice


class CodexConfigurationRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    filter: CodexChoiceRequest
    theses: CodexChoiceRequest


class CodexModelDescriptor(WireModel):
    model_config = ConfigDict(extra="forbid")
    default: StrictBool
    default_reasoning_effort: StrictStr
    display_name: StrictStr
    fast_supported: StrictBool
    model: StrictStr
    reasoning_efforts: list[StrictStr]


class CollectionCounts(WireModel):
    model_config = ConfigDict(extra="forbid")
    collecting: StrictInt = Field(..., ge=0)
    complete: StrictInt = Field(..., ge=0)
    error: StrictInt = Field(..., ge=0)
    never: StrictInt = Field(..., ge=0)
    paused: StrictInt = Field(..., ge=0)
    queued: StrictInt = Field(..., ge=0)
    unavailable: StrictInt = Field(..., ge=0)
    waiting: StrictInt = Field(..., ge=0)


class ElapsedSeconds(RootModel[StrictFloat]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictFloat = Field(..., ge=0.0)


class CollectionRequestFailure(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=0)
    error_type: StrictStr
    first_at: StrictFloat = Field(..., ge=0.0)
    http_status: StrictInt | None
    last_at: StrictFloat = Field(..., ge=0.0)
    message: StrictStr
    message_truncated: StrictBool
    method: StrictStr
    occurred_at: StrictFloat = Field(..., ge=0.0)
    original_url: StrictStr | None
    purpose: StrictStr
    redacted: StrictBool
    url: StrictStr


class LastSuccessSeconds(RootModel[StrictFloat]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictFloat = Field(..., ge=0.0)


class CompletionPreview(WireModel):
    model_config = ConfigDict(extra="forbid")
    cards_count: StrictInt = Field(..., ge=0, le=9007199254740991)
    publications_count: StrictInt = Field(..., ge=0, le=9007199254740991)
    token: StrictStr = Field(..., min_length=1)


class CompletionRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    token: StrictStr = Field(..., max_length=100, min_length=1)


class CredentialsClear(WireModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["clear"]


class CredentialsKeep(WireModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["keep"]


class CredentialsReplace(WireModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["replace"]
    password: StrictStr = Field(..., max_length=4096)
    username: StrictStr = Field(..., max_length=4096)


class DefaultSettingOrigin(WireModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["default"]


class DiagnosticClearSuccess(WireModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["cleared"]


class Streams(RootModel[StrictInt]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictInt = Field(..., ge=0, le=9007199254740991)


class DiagnosticIgnored(WireModel):
    model_config = ConfigDict(extra="forbid")
    reason: Literal["material_missing"]
    state: Literal["ignored"]


class DiagnosticPersistenceFailure(WireModel):
    model_config = ConfigDict(extra="forbid")
    message: StrictStr
    state: Literal["persistence_failure"]


class DiagnosticId(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(..., min_length=1)


class ExplicitLifetimePolicy(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["explicit"]


class FeedAvatarUrl(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(
        ...,
        examples=[
            "/api/v3/feeds/example/avatar/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ],
        pattern="^/api/v3/feeds/[^/]+/avatar/[a-f0-9]{64}$",
    )


class FeedConnectionUrl(RootModel[AnyUrl]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: AnyUrl = Field(..., examples=["https://example.test/feed.xml"])


class FeedUrlRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    url: FeedConnectionUrl


class HistoryAbsent(WireModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["absent"]


class HistoryStopReason(
    RootModel[
        Literal[
            "count_reached",
            "date_boundary",
            "no_continuation",
            "archive_end",
            "request_failed",
            "cycle",
            "page_limit",
            "ambiguous_continuation",
            "cancelled",
        ]
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal[
        "count_reached",
        "date_boundary",
        "no_continuation",
        "archive_end",
        "request_failed",
        "cycle",
        "page_limit",
        "ambiguous_continuation",
        "cancelled",
    ] = Field(..., examples=["no_continuation"])


class Importance(RootModel[Literal["normal", "elevated", "high"]]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal["normal", "elevated", "high"] = Field(..., examples=["normal"])


class LocalProcessorCheck(WireModel):
    model_config = ConfigDict(extra="forbid")
    locality: Literal["local", "remote"]
    model: StrictStr
    models: list[StrictStr]


class LocalProcessorConfiguration(WireModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: StrictStr = Field(..., max_length=2000, title="Endpoint")
    local_execution: StrictBool = Field(..., title="Local Execution")
    model: StrictStr = Field(..., max_length=200, min_length=1, title="Model")


class LocalProcessorConfigurationRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: StrictStr = Field(..., max_length=2000, title="Endpoint")
    local_execution: StrictBool = Field(default=False, title="Local Execution")
    model: StrictStr = Field(..., max_length=200, min_length=1, title="Model")


class LocalProcessorState(WireModel):
    model_config = ConfigDict(extra="forbid")
    configuration: LocalProcessorConfiguration | None


class MediaUrl(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(
        ...,
        examples=["/api/v3/materials/example/images/image.png"],
        pattern="^/api/v3/materials/",
    )


class OkoSettingsTarget(WireModel):
    model_config = ConfigDict(extra="forbid")
    owner: Literal["global"]
    scope: Literal["oko"]


class OpaqueId(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(..., examples=["example"], min_length=1)


class PositiveDecimal(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(
        ..., examples=["20"], max_length=4096, pattern="^[1-9][0-9]*$"
    )


class PowerRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class ProblemCode(
    RootModel[
        Literal[
            "processor_not_configured",
            "public_ai_not_allowed",
            "source_unavailable",
            "material_incomplete",
            "processing_failed",
            "youtube_rate_limited",
            "storage_unavailable",
            "material_save_failed",
            "material_read_failed",
        ]
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal[
        "processor_not_configured",
        "public_ai_not_allowed",
        "source_unavailable",
        "material_incomplete",
        "processing_failed",
        "youtube_rate_limited",
        "storage_unavailable",
        "material_save_failed",
        "material_read_failed",
    ] = Field(..., examples=["processor_not_configured"])


class ProcessorId(RootModel[Literal["codex", "llamacpp"]]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal["codex", "llamacpp"] = Field(..., examples=["codex"])


class ProcessorResource(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["processor"]
    processor_id: ProcessorId


class ProcessorSelection1(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(
        ..., examples=["codex"], max_length=200, pattern="^llamacpp:.+$"
    )


class ProcessorSelection(RootModel[Literal["codex", "llamacpp"] | ProcessorSelection1]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal["codex", "llamacpp"] | ProcessorSelection1 = Field(
        ..., examples=["codex"]
    )


class PublicationBlock1(WireModel):
    model_config = ConfigDict(extra="allow")
    role: Literal["body", "description"]
    text: StrictStr
    type: Literal["text"]


class RemovedItem(WireModel):
    model_config = ConfigDict(extra="allow")
    block_index: StrictInt = Field(..., ge=0)
    publication_id: OpaqueId
    text: StrictStr


class Point(WireModel):
    model_config = ConfigDict(extra="allow")
    source_publication_ids: list[OpaqueId]
    text: StrictStr


class PublicationSummary(WireModel):
    model_config = ConfigDict(extra="forbid")
    points: list[Point] | MISSING = MISSING


class ReadingFolder(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=0, le=9007199254740991)
    id: OpaqueId
    position: StrictInt = Field(
        ...,
        description="Persisted ordering position; legacy folders may have negative positions.",
        ge=-9007199254740991,
        le=9007199254740991,
    )
    title: StrictStr


class ReadingStorageId(RootModel[UUID]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: UUID = Field(..., examples=["3f003741-d0c7-4e62-8d12-55fb652f404a"])


class RecoveryConfigureProcessor(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["configure_processor"]
    processor_id: ProcessorId


class RecoveryMaterials(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["inspect_materials", "retry_filter", "retry_material", "retry_theses"]
    material_ids: list[OpaqueId] = Field(..., min_length=1)


class RemoveFeedResult(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_id: OpaqueId
    state: Literal["deleted"]


class RenameFolderRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    title: StrictStr = Field(
        ...,
        description="Trimmed before saving. Must be unique among current folder titles (case-sensitive).",
        max_length=200,
        min_length=1,
        pattern="\\S",
    )


class RetrySettings(WireModel):
    model_config = ConfigDict(extra="forbid")
    initial_seconds: StrictInt = Field(..., ge=60, le=3600)
    max_seconds: StrictInt = Field(..., ge=60, le=3600)


class RuntimeResource(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["runtime"]


class SettingKey(
    RootModel[
        Literal[
            "originals",
            "theses",
            "prompt_theses",
            "prompt_filters",
            "filter_enabled",
            "processor",
        ]
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal[
        "originals",
        "theses",
        "prompt_theses",
        "prompt_filters",
        "filter_enabled",
        "processor",
    ] = Field(..., examples=["originals"])


class FeedRefreshMinutes(RootModel[StrictInt]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictInt = Field(
        ...,
        description="Global Oko setting only; minutes between automatic collection rounds. Null resets to 15.",
        ge=1,
        le=1440,
    )


class PromptFilters(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(..., max_length=20000)


class PromptTheses(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(..., max_length=20000)


class RetryInitialSeconds(RootModel[StrictInt]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictInt = Field(
        ...,
        description="Global initial delay for temporary pipeline failures, seconds. Null resets to 60.",
        ge=60,
        le=3600,
    )


class RetryMaxSeconds(RootModel[StrictInt]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictInt = Field(
        ...,
        description="Global maximum exponential retry delay, seconds. Must not be lower than the effective initial delay. Null resets to 3600. Source waits are preserved.",
        ge=60,
        le=3600,
    )


class TelegramHttpRps(RootModel[StrictFloat]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictFloat = Field(
        ...,
        description="Global Oko setting only; requests per second for Telegram HTML and each media origin. Null resets to 2. Forced waits are preserved.",
        ge=0.1,
        le=10.0,
    )


class SettingsPatch(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_refresh_minutes: FeedRefreshMinutes | None | MISSING = Field(
        default=MISSING,
        description="Global Oko setting only; minutes between automatic collection rounds. Null resets to 15.",
    )
    filter_enabled: StrictBool | None | MISSING = MISSING
    originals: StrictBool | None | MISSING = MISSING
    processor: ProcessorSelection | None | MISSING = MISSING
    prompt_filters: PromptFilters | None | MISSING = MISSING
    prompt_theses: PromptTheses | None | MISSING = MISSING
    retry_initial_seconds: RetryInitialSeconds | None | MISSING = Field(
        default=MISSING,
        description="Global initial delay for temporary pipeline failures, seconds. Null resets to 60.",
    )
    retry_max_seconds: RetryMaxSeconds | None | MISSING = Field(
        default=MISSING,
        description="Global maximum exponential retry delay, seconds. Must not be lower than the effective initial delay. Null resets to 3600. Source waits are preserved.",
    )
    telegram_http_rps: TelegramHttpRps | None | MISSING = Field(
        default=MISSING,
        description="Global Oko setting only; requests per second for Telegram HTML and each media origin. Null resets to 2. Forced waits are preserved.",
    )
    theses: StrictBool | None | MISSING = MISSING


class SourceLocator(RootModel[StrictStr]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictStr = Field(
        ...,
        description="Saved source address or identifier, retained verbatim. New connections validate the locator against their adapter; this value is not a filesystem path.",
        examples=["example"],
        min_length=1,
    )


class SourceUrl(RootModel[AnyUrl]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: AnyUrl = Field(..., examples=["https://example.test/post/1"])


class StatusProblem(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_id: OpaqueId | None
    id: StrictStr
    message: StrictStr


class StatusProgress(WireModel):
    model_config = ConfigDict(extra="forbid")
    completed: StrictInt | None = Field(..., ge=0)
    state: Literal["idle", "running"]
    total: StrictInt | None = Field(..., ge=0)


class StoredOverrides(WireModel):
    model_config = ConfigDict(extra="forbid")
    filter_enabled: StrictBool | MISSING = MISSING
    originals: StrictBool | MISSING = MISSING
    processor: ProcessorSelection | MISSING = MISSING
    prompt_filters: StrictStr | MISSING = Field(default=MISSING, max_length=20000)
    prompt_theses: StrictStr | MISSING = Field(default=MISSING, max_length=20000)
    theses: StrictBool | MISSING = MISSING


class SubscriptionFolder(WireModel):
    model_config = ConfigDict(extra="forbid")
    id: OpaqueId
    position: StrictInt = Field(
        ...,
        description="Persisted ordering position; legacy folders may have negative positions.",
        ge=-9007199254740991,
        le=9007199254740991,
    )
    title: StrictStr


class TelegramUnconfiguredAccess(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["unconfigured"]
    source_locator: StrictStr = Field(..., min_length=1)


class TelegramWebAccess(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["web"]
    preview_url: SourceUrl
    username: StrictStr = Field(..., min_length=1)


class TelegramWebAccessRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["web"]


class Timestamp(RootModel[datetime]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: datetime = Field(
        ...,
        description="RFC 3339 timestamp with a mandatory timezone offset, normalized to UTC in responses.",
        examples=["2026-10-15T10:00:00Z"],
    )


class WaitingReason(
    RootModel[
        Literal[
            "processor_unavailable",
            "processor_not_configured",
            "public_ai_not_allowed",
            "source_unavailable",
            "youtube_rate_limited",
            "storage_unavailable",
            "retry_scheduled",
        ]
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: Literal[
        "processor_unavailable",
        "processor_not_configured",
        "public_ai_not_allowed",
        "source_unavailable",
        "youtube_rate_limited",
        "storage_unavailable",
        "retry_scheduled",
    ] = Field(..., examples=["processor_unavailable"])


class WorkIdle(WireModel):
    model_config = ConfigDict(extra="forbid")
    phase: Literal["idle"]


class Total(RootModel[StrictInt]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictInt = Field(..., ge=0, le=9007199254740991)


class WorkProgress(WireModel):
    model_config = ConfigDict(extra="forbid")
    completed: StrictInt = Field(..., ge=0, le=9007199254740991)
    total: Total | None


class WorkWaiting(WireModel):
    model_config = ConfigDict(extra="forbid")
    phase: Literal["waiting"]
    reason: WaitingReason
    retry_at: Timestamp | None


class Strikes(RootModel[StrictInt]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: StrictInt = Field(
        ...,
        description="Number of consecutive limits, or null when the legacy value is unknown.",
        ge=0,
        le=9007199254740991,
    )


class YouTubeState(WireModel):
    model_config = ConfigDict(extra="forbid")
    address: StrictStr
    admission: Literal["ready", "paused", "waiting"]
    has_password: StrictBool
    has_username: StrictBool
    mode: Literal["direct", "proxy"]
    reason: WaitingReason | None
    retry_at: Timestamp | None
    strikes: Strikes | None = Field(
        ...,
        description="Number of consecutive limits, or null when the legacy value is unknown.",
    )


class CardListItem(WireModel):
    model_config = ConfigDict(extra="forbid")
    external_attachment_kinds: list[
        Literal["audio", "video", "image", "document", "unsupported"]
    ]
    feed_id: OpaqueId
    hidden: StrictBool
    id: OpaqueId
    loading: StrictBool
    preview_url: MediaUrl | None
    published_at: Timestamp | None
    source_url: SourceUrl | None = Field(
        ..., description="Null only when a damaged publication has no valid source URL."
    )
    title: StrictStr
    viewed: StrictBool = False


class CardPage(WireModel):
    model_config = ConfigDict(extra="forbid")
    items: list[CardListItem]
    next_cursor: OpaqueId | None
    total: StrictInt = Field(..., ge=0)


class CardReadRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[OpaqueId]


class ClientDiagnosticEvent(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(default=1, ge=1, le=1000000, title="Count")
    error_type: StrictStr = Field(default="Error", max_length=200, title="Error Type")
    event_id: StrictStr | MISSING = Field(
        default=MISSING, max_length=100, min_length=1, title="Event Id"
    )
    first_at: Timestamp | MISSING = MISSING
    location: StrictStr = Field(default="", max_length=1000, title="Location")
    material_ids: list[OpaqueId] | MISSING = Field(default=MISSING, max_length=1000)
    message: StrictStr = Field(..., max_length=4000, title="Message")
    occurred_at: Timestamp | MISSING = MISSING
    sequence: StrictInt = Field(default=1, ge=1, le=9007199254740991, title="Sequence")
    source: StrictStr = Field(..., max_length=500, min_length=1, title="Source")
    stream_id: StrictStr = Field(default="", max_length=100, title="Stream Id")
    traceback: StrictStr = Field(default="", title="Traceback")


class CodexModelCatalog(WireModel):
    model_config = ConfigDict(extra="forbid")
    models: list[CodexModelDescriptor]


class CollectionFailure(WireModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: StrictStr
    error_type: StrictStr
    message: StrictStr
    message_truncated: StrictBool
    occurred_at: Timestamp
    operation_id: StrictStr
    request_count: StrictInt = Field(..., ge=0)
    requests: list[CollectionRequestFailure] = Field(..., max_length=100)
    resolved: StrictBool
    source: Literal["server", "worker"]
    traceback: StrictStr
    traceback_truncated: StrictBool


class CollectionOperation(WireModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: StrictStr | None
    elapsed_seconds: ElapsedSeconds | None
    finished_at: Timestamp | None
    kind: Literal["discover", "fetch"]
    last_error: CollectionFailure | None
    operation_id: StrictStr
    queued_at: Timestamp | None
    reason: StrictStr
    retry_at: Timestamp | None
    stage: StrictStr
    started_at: Timestamp | None
    state: Literal[
        "collecting",
        "queued",
        "waiting",
        "error",
        "paused",
        "complete",
        "never",
        "unavailable",
    ]
    time_kind: Literal["attempt", "waiting", "queue"]


class CollectionSource(WireModel):
    model_config = ConfigDict(extra="forbid")
    access: StrictStr
    error_count: StrictInt = Field(..., ge=0)
    feed_id: OpaqueId
    has_details: StrictBool
    history: StrictStr | None
    last_success_at: Timestamp | None
    last_success_seconds: LastSuccessSeconds | None
    operation: CollectionOperation | None
    operation_count: StrictInt = Field(..., ge=0)
    source_kind: StrictStr
    source_url: StrictStr
    state: Literal[
        "collecting",
        "queued",
        "waiting",
        "error",
        "paused",
        "complete",
        "never",
        "unavailable",
    ]
    title: StrictStr
    waiting_count: StrictInt = Field(..., ge=0)


class CredentialsChange(
    RootModel[CredentialsKeep | CredentialsClear | CredentialsReplace]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: CredentialsKeep | CredentialsClear | CredentialsReplace = Field(
        ..., discriminator="action", examples=[{"action": "keep"}]
    )


class DiagnosticClearResult(
    RootModel[DiagnosticClearSuccess | DiagnosticPersistenceFailure]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: DiagnosticClearSuccess | DiagnosticPersistenceFailure = Field(
        ..., discriminator="state", examples=[{"state": "cleared"}]
    )


class DiagnosticEntry(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=1, le=9007199254740991)
    error_type: StrictStr
    first_at: Timestamp
    id: StrictStr = Field(..., min_length=1)
    last_at: Timestamp
    location: StrictStr
    material_ids: list[OpaqueId]
    message: StrictStr
    source: StrictStr
    streams: dict[str, Streams]
    traceback: StrictStr


class DiagnosticJournal(WireModel):
    model_config = ConfigDict(extra="forbid")
    groups: list[DiagnosticEntry]
    persistence_error: StrictStr | None


class EffectiveFeedRefreshMinutes(WireModel):
    model_config = ConfigDict(extra="forbid")
    origin: DefaultSettingOrigin | OkoSettingsTarget = Field(..., discriminator="scope")
    value: StrictInt = Field(..., ge=1, le=1440)


class EffectiveTelegramHttpRps(WireModel):
    model_config = ConfigDict(extra="forbid")
    origin: DefaultSettingOrigin | OkoSettingsTarget = Field(..., discriminator="scope")
    value: StrictFloat = Field(..., ge=0.1, le=10.0)


class FeedActivity(WireModel):
    model_config = ConfigDict(extra="forbid")
    created: Timestamp | None = Field(
        ...,
        description="Time this subscription was created in Oko. Null when the date is unknown.",
    )
    description: StrictStr | None = Field(
        ...,
        description="Description of the external source, not an individual publication. Null means no metadata has been received.",
    )
    marked_read: Timestamp | None = Field(
        ...,
        description="Last committed transition of at least one publication of this feed to viewed in Oko; Telegram read acknowledgements and deletion do not advance it.",
    )
    modified: Timestamp | None = Field(
        ...,
        description="Last actual change to this feed own settings, excluding inherited changes and collection.",
    )
    unread: StrictInt = Field(
        ...,
        description="Known original publications not viewed in Oko, including hidden, pending and unavailable publications. Independent of visible cards and Telegram read status.",
        ge=0,
        le=9007199254740991,
    )
    updated: Timestamp | None = Field(
        ...,
        description="Last successfully admitted discovery result, including an empty result; failures do not advance this timestamp.",
    )


class FeedCandidate(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["rss", "youtube"]
    title: StrictStr
    url: SourceUrl


class FeedCollectionTarget(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_id: OpaqueId
    scope: Literal["feed"]


class FeedPatchRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: OpaqueId | MISSING = MISSING
    importance: Importance | MISSING = MISSING
    new_folder: StrictStr | MISSING = Field(
        default=MISSING,
        description="Trimmed before saving; case-sensitive uniqueness.",
        max_length=200,
        min_length=1,
        pattern="\\S",
    )
    public_ai: StrictBool | MISSING = MISSING
    title: StrictStr | MISSING = Field(
        default=MISSING,
        description="Local feed title. Trimmed before saving; must contain 1 to 200 characters after trimming. Does not change source identity.",
    )
    transport: Literal["rss", "youtube"] | None | MISSING = MISSING


class FeedResource(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_id: OpaqueId
    kind: Literal["feed"]


class FeedSettingsTarget(WireModel):
    model_config = ConfigDict(extra="forbid")
    owner: OpaqueId
    scope: Literal["feed"]


class FolderCollectionTarget(WireModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: OpaqueId
    scope: Literal["folder"]


class FolderSettingsTarget(WireModel):
    model_config = ConfigDict(extra="forbid")
    owner: OpaqueId
    scope: Literal["folder"]


class HistoryCountSelection(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: PositiveDecimal
    mode: Literal["count"]


class HistoryDiscoveryProblem(WireModel):
    model_config = ConfigDict(extra="forbid")
    code: WaitingReason
    message: StrictStr = Field(
        ...,
        description="Server-produced publication text after accepted filtering; clients do not reapply business filtering rules.",
    )
    retry_at: Timestamp | None


class HistoryItemFailure(WireModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal["source_unavailable", "material_incomplete", "storage_unavailable"]
    material_id: OpaqueId
    message: StrictStr


class HistoryProgress(WireModel):
    model_config = ConfigDict(extra="forbid")
    available: StrictInt = Field(..., ge=0, le=9007199254740991)
    discovery_problem: HistoryDiscoveryProblem | None
    errors: list[HistoryItemFailure]
    incomplete: StrictInt = Field(..., ge=0, le=9007199254740991)
    loaded: StrictInt = Field(..., ge=0, le=9007199254740991)
    manifest_complete: StrictBool = Field(
        ...,
        description="The selected archive composition is fixed; distinct from discovery scan completion.",
    )
    requests: StrictInt = Field(..., ge=0, le=9007199254740991)
    retrying: StrictInt = Field(..., ge=0, le=9007199254740991)
    scan_complete: StrictBool
    stop_reason: HistoryStopReason | None = Field(
        default=None,
        description="Why discovery ended; null for unfinished or historical runs with no recorded reason.",
    )
    unavailable: StrictInt = Field(..., ge=0, le=9007199254740991)
    viewed: StrictInt = Field(..., ge=0, le=9007199254740991)
    warnings: list[StrictStr]


class HistoryRun(WireModel):
    model_config = ConfigDict(extra="forbid")
    progress: HistoryProgress
    run: StrictStr = Field(..., min_length=1)
    selection: HistoryCountSelection
    state: Literal["discovering", "fetching", "complete"]


class HistoryWaiting(WireModel):
    model_config = ConfigDict(extra="forbid")
    progress: HistoryProgress
    reason: WaitingReason
    retry_at: Timestamp | None
    run: StrictStr = Field(..., min_length=1)
    selection: HistoryCountSelection
    state: Literal["waiting"]


class MaterialResource(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["material"]
    material_id: OpaqueId


class NavigationEntry(WireModel):
    model_config = ConfigDict(extra="forbid")
    avatar_url: FeedAvatarUrl | None
    connection: StrictStr
    count: StrictInt = Field(..., ge=0)
    has_unviewed: StrictBool
    id: OpaqueId
    kind: StrictStr
    telegram_access: Literal["web", "client", "unconfigured"] | None
    title: StrictStr


class NavigationFolder(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=0)
    feeds: list[NavigationEntry]
    id: OpaqueId
    title: StrictStr


class NavigationResponse(WireModel):
    model_config = ConfigDict(extra="forbid")
    folders: list[NavigationFolder]
    total: StrictInt = Field(..., ge=0)


class NewFeedVerification(WireModel):
    model_config = ConfigDict(extra="forbid")
    candidate: FeedCandidate
    state: Literal["new"]
    verification: StrictStr = Field(..., min_length=1)


class PublicationBlock2(WireModel):
    model_config = ConfigDict(extra="allow")
    author: StrictStr | None
    source_url: SourceUrl | None
    text: StrictStr
    type: Literal["quote"]


class PublicationBlock3(WireModel):
    model_config = ConfigDict(extra="allow")
    caption: StrictStr | None | MISSING = MISSING
    language: StrictStr | None | MISSING = MISSING
    media_id: OpaqueId
    presentation: Literal["circle"] | MISSING = MISSING
    publication_url: SourceUrl | None
    role: Literal["image", "cover", "video", "audio", "attachment", "subtitles"]
    source_url: SourceUrl | None
    type: Literal["media"]


class PublicationBlock4(WireModel):
    model_config = ConfigDict(extra="allow")
    publication_id: OpaqueId
    source_url: SourceUrl
    type: Literal["publication"]


class PublicationBlock5(WireModel):
    model_config = ConfigDict(extra="allow")
    author: StrictStr | None | MISSING = MISSING
    duration: StrictStr | None | MISSING = MISSING
    kind: Literal["image", "video", "audio", "document", "unsupported", "web"]
    poster_media_id: OpaqueId | None | MISSING = MISSING
    reason: StrictStr | None | MISSING = MISSING
    restriction: StrictStr | None | MISSING = MISSING
    size_label: StrictStr | None | MISSING = MISSING
    title: StrictStr | None | MISSING = MISSING
    type: Literal["external_media"]
    url: SourceUrl


class PublicationBlock(
    RootModel[
        PublicationBlock1
        | PublicationBlock2
        | PublicationBlock3
        | PublicationBlock4
        | PublicationBlock5
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: (
        PublicationBlock1
        | PublicationBlock2
        | PublicationBlock3
        | PublicationBlock4
        | PublicationBlock5
    ) = Field(..., examples=[{"role": "body", "text": "Example", "type": "text"}])


class PublicationDocument(WireModel):
    model_config = ConfigDict(extra="forbid")
    blocks: list[PublicationBlock] | MISSING = MISSING
    extra: dict[str, Any] | MISSING = MISSING


class PublicationFilteredContent(WireModel):
    model_config = ConfigDict(extra="forbid")
    blocks: list[PublicationBlock] | MISSING = MISSING
    hidden: StrictBool | MISSING = MISSING
    reason: StrictStr | MISSING = MISSING
    removed: list[RemovedItem] | MISSING = MISSING


class Job(WireModel):
    model_config = ConfigDict(extra="forbid")
    object_id: StrictStr
    operation: StrictStr
    reason_code: StrictStr | None
    reason_message: StrictStr | None
    retry_at: Timestamp | None
    status: Literal[
        "blocked", "pending", "running", "done", "failed", "unavailable", "cancelled"
    ]


class LinkedPublication(WireModel):
    model_config = ConfigDict(extra="forbid")
    content: PublicationDocument
    id: OpaqueId
    source_url: SourceUrl
    status: Literal[
        "pending_collection",
        "pending_filtering",
        "filter_out",
        "pending_summary",
        "ready",
    ]
    title: StrictStr


class MediaItem(WireModel):
    model_config = ConfigDict(extra="forbid")
    id: OpaqueId
    kind: Literal["image", "video", "audio", "circle", "file"]
    mime: StrictStr | None
    name: StrictStr
    reason_code: StrictStr | None
    reason_message: StrictStr | None
    role: Literal["image", "attachment"]
    size_bytes: StrictInt | None = Field(..., ge=0)
    source_url: SourceUrl | None
    status: Literal["pending_download", "ready", "unavailable"]
    url: MediaUrl | None


class PublicationResponse(WireModel):
    model_config = ConfigDict(extra="forbid")
    content: PublicationDocument
    discovered_at: Timestamp
    external_id: StrictStr
    feed_id: OpaqueId
    filtered_content: PublicationFilteredContent
    id: OpaqueId
    jobs: list[Job]
    linked_publications: list[LinkedPublication]
    media: list[MediaItem]
    media_ids: list[OpaqueId]
    platform: Literal[
        "telegram", "youtube", "telegraph", "instagram", "twitter", "other_web", "rss"
    ]
    processing_metadata: dict[str, Any]
    published_at: Timestamp | None
    source_url: SourceUrl
    status: Literal[
        "pending_collection",
        "pending_filtering",
        "filter_out",
        "pending_summary",
        "ready",
    ]
    summarized_content: PublicationSummary
    title: StrictStr


class QuotaWindow(WireModel):
    model_config = ConfigDict(extra="forbid")
    resets_at: Timestamp | None
    used_percent: StrictFloat = Field(..., ge=0.0, le=100.0)


class SettingOrigin(
    RootModel[
        DefaultSettingOrigin
        | OkoSettingsTarget
        | FolderSettingsTarget
        | FeedSettingsTarget
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: (
        DefaultSettingOrigin
        | OkoSettingsTarget
        | FolderSettingsTarget
        | FeedSettingsTarget
    ) = Field(..., discriminator="scope", examples=[{"scope": "default"}])


class SettingsTarget(
    RootModel[OkoSettingsTarget | FolderSettingsTarget | FeedSettingsTarget]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: OkoSettingsTarget | FolderSettingsTarget | FeedSettingsTarget = Field(
        ..., discriminator="scope", examples=[{"owner": "global", "scope": "oko"}]
    )


class SourceState(WireModel):
    model_config = ConfigDict(extra="forbid")
    changes: StrictStr | None
    feed_id: OpaqueId
    gap: StrictStr | None
    message: StrictStr | None
    reason: WaitingReason | None
    state: Literal["ready", "collecting", "unavailable"]
    title: StrictStr


class StatusSummary(WireModel):
    model_config = ConfigDict(extra="forbid")
    api_version: StrictStr = Field(..., pattern="^\\d+\\.\\d+\\.\\d+$")
    collection: StatusProgress
    diagnostic_count: StrictInt = Field(..., ge=0, le=9007199254740991)
    diagnostic_persistence_error: StrictStr | None
    enabled: StrictBool
    lifetime: ExplicitLifetimePolicy
    problems: list[StatusProblem]
    processing: StatusProgress
    runtime_state: Literal["running", "disabled", "stopping", "stopped", "unavailable"]
    sources: list[SourceState]
    work_allowed: StrictBool


class TelegramAccess(RootModel[TelegramUnconfiguredAccess | TelegramWebAccess]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: TelegramUnconfiguredAccess | TelegramWebAccess = Field(
        ...,
        discriminator="kind",
        examples=[
            {
                "kind": "web",
                "preview_url": "https://example.test/post/1",
                "username": "example",
            }
        ],
    )


class TelegramConnectRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    access: TelegramWebAccessRequest | MISSING = MISSING
    feed_id: OpaqueId | MISSING = Field(
        default=MISSING,
        description="Explicitly change access for this existing Telegram feed. Preserve its settings and publications; verify source identity before applying.",
    )
    folder: StrictStr = Field(..., max_length=200, min_length=1)
    initial_history: HistoryCountSelection = Field(
        default={"count": "20", "mode": "count"},
        description="Omitted entire field defaults to count 20. Explicit null or an incomplete object is invalid.",
        validate_default=True,
    )
    source_locator: StrictStr = Field(..., max_length=4000, min_length=1)


class TelegramConnectResult(WireModel):
    model_config = ConfigDict(extra="forbid")
    access: TelegramWebAccess
    feed_id: OpaqueId


class WorkCollecting(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_id: OpaqueId | None
    phase: Literal["collecting"]
    progress: WorkProgress


class WorkProcessing(WireModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["filter", "theses"]
    phase: Literal["processing"]
    progress: WorkProgress


class YouTubePatchRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    address: StrictStr | MISSING = Field(default=MISSING, max_length=4096)
    credentials: CredentialsChange | MISSING = MISSING
    mode: Literal["direct", "proxy"] | MISSING = MISSING


class AddFeedRequest(WireModel):
    model_config = ConfigDict(extra="forbid")
    folder: StrictStr = Field(default="Без папки", max_length=200, min_length=1)
    initial_history: HistoryCountSelection = Field(
        default={"count": "20", "mode": "count"},
        description="Omitted entire field defaults to count 20. Explicit null or an incomplete object is invalid.",
        validate_default=True,
    )
    title: StrictStr = Field(..., max_length=200, min_length=1)
    url: FeedConnectionUrl
    verification: StrictStr = Field(..., max_length=100, min_length=1)


class AffectedResource(
    RootModel[MaterialResource | FeedResource | ProcessorResource | RuntimeResource]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: MaterialResource | FeedResource | ProcessorResource | RuntimeResource = Field(
        ...,
        discriminator="kind",
        examples=[{"kind": "material", "material_id": "example"}],
    )


class CodexAvailable(WireModel):
    model_config = ConfigDict(extra="forbid")
    auth: Literal["chatgpt", "api_key"]
    limits_checked: StrictBool
    local: StrictBool
    quota_windows: list[QuotaWindow]
    state: Literal["available"]
    version: StrictStr | None


class CodexUnavailable(WireModel):
    model_config = ConfigDict(extra="forbid")
    auth: Literal["unknown", "missing", "chatgpt", "api_key", "unchecked"]
    limits_checked: StrictBool
    local: StrictBool | None
    message: StrictStr
    quota_windows: list[QuotaWindow]
    reason: Literal[
        "not_installed", "not_authenticated", "quota_exhausted", "unavailable"
    ]
    state: Literal["unavailable"]
    version: StrictStr | None


class CollectionDetails(WireModel):
    model_config = ConfigDict(extra="forbid")
    instance_id: StrictStr
    last_error: CollectionFailure | None
    observed_at: Timestamp
    operations: list[CollectionOperation]
    revision: StrictInt = Field(..., ge=0)
    source: CollectionSource
    work_allowed: StrictBool


class CollectionSnapshot(WireModel):
    model_config = ConfigDict(extra="forbid")
    counts: CollectionCounts
    instance_id: StrictStr
    observed_at: Timestamp
    revision: StrictInt = Field(..., ge=0)
    sources: list[CollectionSource]
    work_allowed: StrictBool


class CollectionTarget(
    RootModel[AllCollectionTarget | FeedCollectionTarget | FolderCollectionTarget]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: AllCollectionTarget | FeedCollectionTarget | FolderCollectionTarget = Field(
        ..., discriminator="scope", examples=[{"scope": "all"}]
    )


class DiagnosticAccepted(WireModel):
    model_config = ConfigDict(extra="forbid")
    entry: DiagnosticEntry
    state: Literal["accepted"]


class DiagnosticReceipt(
    RootModel[DiagnosticIgnored | DiagnosticAccepted | DiagnosticPersistenceFailure]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: DiagnosticIgnored | DiagnosticAccepted | DiagnosticPersistenceFailure = Field(
        ...,
        discriminator="state",
        examples=[
            {
                "entry": {
                    "count": 1,
                    "error_type": "example",
                    "first_at": "2026-10-15T10:00:00Z",
                    "id": "example",
                    "last_at": "2026-10-15T10:00:00Z",
                    "location": "example",
                    "material_ids": [],
                    "message": "example",
                    "source": "example",
                    "streams": {},
                    "traceback": "example",
                },
                "state": "accepted",
            }
        ],
    )


class EffectiveProcessor(WireModel):
    model_config = ConfigDict(extra="forbid")
    origin: SettingOrigin
    value: ProcessorSelection


class EffectivePrompt(WireModel):
    model_config = ConfigDict(extra="forbid")
    origin: SettingOrigin
    value: StrictStr = Field(..., max_length=20000)


class EffectiveToggle(WireModel):
    model_config = ConfigDict(extra="forbid")
    origin: SettingOrigin
    value: StrictBool


class ExistingTelegramFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    access: TelegramAccess
    feed_id: OpaqueId
    title: StrictStr


class FailureDetails(WireModel):
    model_config = ConfigDict(extra="forbid")
    existing_feeds: list[ExistingTelegramFeed] | MISSING = Field(
        default=MISSING, min_length=1
    )
    preview: CompletionPreview | MISSING = MISSING


class HistoryCancelled(WireModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["cancelled"]
    progress: HistoryProgress
    run: StrictStr = Field(..., min_length=1)
    selection: HistoryCountSelection
    state: Literal["cancelled"]


class HistoryNotStarted(WireModel):
    model_config = ConfigDict(extra="forbid")
    progress: HistoryProgress
    selection: HistoryCountSelection
    state: Literal["not_started"]


class HistoryPaused(WireModel):
    model_config = ConfigDict(extra="forbid")
    paused_phase: Literal["not_started", "discovering", "fetching", "waiting"]
    progress: HistoryProgress
    run: StrictStr = Field(..., min_length=1)
    selection: HistoryCountSelection
    state: Literal["paused"]


class HistoryState(
    RootModel[
        HistoryAbsent
        | HistoryNotStarted
        | HistoryPaused
        | HistoryWaiting
        | HistoryCancelled
        | HistoryRun
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: (
        HistoryAbsent
        | HistoryNotStarted
        | HistoryPaused
        | HistoryWaiting
        | HistoryCancelled
        | HistoryRun
    ) = Field(..., examples=[{"state": "absent"}])


class RecoveryChangeSetting(WireModel):
    model_config = ConfigDict(extra="forbid")
    keys: list[SettingKey] = Field(..., min_length=1)
    kind: Literal["change_setting"]
    target: SettingsTarget


class RecoveryRetryCollection(WireModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["retry_collection"]
    target: CollectionTarget


class RssSubscriptionFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    connection: Literal["ready", "needs_connection", "unavailable"] = Field(
        ...,
        description="ready normalizes saved connected; unresolved identity or missing transport remain distinct domain states.",
    )
    folder_id: OpaqueId
    history: HistoryState
    id: OpaqueId
    identity: StrictStr = Field(..., min_length=1)
    importance: Importance
    kind: Literal["rss"]
    original_urls: list[SourceLocator]
    public_ai: StrictBool | None
    title: StrictStr
    transport: Literal["rss"] | None


class TelegramUnconfiguredSubscriptionFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    access: TelegramUnconfiguredAccess
    avatar_url: FeedAvatarUrl | MISSING = MISSING
    connection: Literal["needs_connection"]
    folder_id: OpaqueId
    history: HistoryState
    id: OpaqueId
    identity: StrictStr = Field(..., min_length=1)
    importance: Importance
    kind: Literal["telegram"]
    original_urls: list[SourceLocator]
    public_ai: StrictBool | None
    title: StrictStr


class TelegramWebSubscriptionFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    access: TelegramWebAccess
    avatar_url: FeedAvatarUrl | MISSING = MISSING
    connection: Literal["ready", "needs_connection", "unavailable"]
    folder_id: OpaqueId
    history: HistoryState
    id: OpaqueId
    identity: StrictStr = Field(..., min_length=1)
    importance: Importance
    kind: Literal["telegram"]
    original_urls: list[SourceLocator]
    public_ai: StrictBool | None
    title: StrictStr


class UnresolvedSubscriptionFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    connection: Literal["ambiguous", "needs_connection", "unavailable"] = Field(
        ...,
        description="ready normalizes saved connected; unresolved identity or missing transport remain distinct domain states.",
    )
    folder_id: OpaqueId
    history: HistoryState
    id: OpaqueId
    identity: StrictStr = Field(..., min_length=1)
    importance: Importance
    kind: Literal["unresolved"]
    original_urls: list[SourceLocator]
    public_ai: StrictBool | None
    title: StrictStr
    transport: Literal["rss"] | None


class WorkEntry(RootModel[WorkIdle | WorkCollecting | WorkProcessing | WorkWaiting]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: WorkIdle | WorkCollecting | WorkProcessing | WorkWaiting = Field(
        ..., discriminator="phase", examples=[{"phase": "idle"}]
    )


class YoutubeSubscriptionFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    connection: Literal["ready", "needs_connection", "unavailable"] = Field(
        ...,
        description="ready normalizes saved connected; unresolved identity or missing transport remain distinct domain states.",
    )
    folder_id: OpaqueId
    history: HistoryState
    id: OpaqueId
    identity: StrictStr = Field(..., min_length=1)
    importance: Importance
    kind: Literal["youtube"]
    original_urls: list[SourceLocator]
    public_ai: StrictBool | None
    title: StrictStr
    transport: Literal["youtube"] | None


class CodexAvailability(RootModel[CodexAvailable | CodexUnavailable]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: CodexAvailable | CodexUnavailable = Field(
        ...,
        discriminator="state",
        examples=[
            {
                "auth": "chatgpt",
                "limits_checked": False,
                "local": False,
                "quota_windows": [],
                "state": "available",
                "version": None,
            }
        ],
    )


class CodexProcessorState(WireModel):
    model_config = ConfigDict(extra="forbid")
    availability: CodexAvailability
    configuration: CodexConfiguration | None


class EffectiveSettingsValues(WireModel):
    model_config = ConfigDict(extra="forbid")
    filter_enabled: EffectiveToggle
    originals: EffectiveToggle
    processor: EffectiveProcessor
    prompt_filters: EffectivePrompt
    prompt_theses: EffectivePrompt
    theses: EffectiveToggle


class ErrorEnvelope(WireModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal[
        "runtime_disabled",
        "folder_name_conflict",
        "folder_not_empty",
        "action_invalid",
        "setting_scope_invalid",
        "source_connection_invalid",
        "processor_choice_invalid",
        "session_required",
        "host_not_allowed",
        "origin_not_allowed",
        "resource_not_found",
        "media_unavailable",
        "version_unavailable",
        "runtime_stopped",
        "composition_changed",
        "verification_expired",
        "history_conflict",
        "duplicate_source",
        "source_identity_conflict",
        "access_immutable",
        "api_version_removed",
        "request_invalid",
        "internal_error",
        "storage_unavailable",
        "processor_unavailable",
        "source_unavailable",
        "storage_changed",
        "cursor_expired",
    ]
    details: FailureDetails | None
    diagnostic_id: DiagnosticId | None
    message: StrictStr


class FeedHistoryState(WireModel):
    model_config = ConfigDict(extra="forbid")
    feed_id: OpaqueId
    history: HistoryState


class FolderSettingsSnapshot(WireModel):
    model_config = ConfigDict(extra="forbid")
    effective: EffectiveSettingsValues
    overrides: StoredOverrides
    owner: OpaqueId
    scope: Literal["folder"]


class OkoSettingsSnapshot(WireModel):
    model_config = ConfigDict(extra="forbid")
    effective: EffectiveSettingsValues
    overrides: StoredOverrides
    owner: Literal["global"]
    scope: Literal["oko"]


class RecoveryIntent(
    RootModel[
        RecoveryConfigureProcessor
        | RecoveryChangeSetting
        | RecoveryMaterials
        | RecoveryRetryCollection
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: (
        RecoveryConfigureProcessor
        | RecoveryChangeSetting
        | RecoveryMaterials
        | RecoveryRetryCollection
    ) = Field(
        ...,
        discriminator="kind",
        examples=[{"kind": "configure_processor", "processor_id": "codex"}],
    )


class RetryingProblem(WireModel):
    model_config = ConfigDict(extra="forbid")
    affected: list[AffectedResource]
    code: ProblemCode
    consequence: StrictStr = Field(
        ...,
        description="Current domain consequence, preserved independently of diagnostic details. No page or navigation instruction.",
    )
    created_at: Timestamp | None = Field(
        ..., description="Creation time, or null when the original time is unknown."
    )
    id: OpaqueId
    message: StrictStr
    recovery: list[RecoveryIntent]
    retry_at: Timestamp | None
    state: Literal["retrying"]
    title: StrictStr = Field(
        ...,
        description="Human-readable subject explanation; clients branch on code, not this text.",
    )


class SubscriptionFeed(
    RootModel[
        TelegramUnconfiguredSubscriptionFeed
        | RssSubscriptionFeed
        | YoutubeSubscriptionFeed
        | UnresolvedSubscriptionFeed
        | TelegramWebSubscriptionFeed
    ]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: (
        TelegramUnconfiguredSubscriptionFeed
        | RssSubscriptionFeed
        | YoutubeSubscriptionFeed
        | UnresolvedSubscriptionFeed
        | TelegramWebSubscriptionFeed
    ) = Field(
        ...,
        examples=[
            {
                "connection": "ready",
                "folder_id": "example",
                "history": {"state": "absent"},
                "id": "example",
                "identity": "example",
                "importance": "normal",
                "kind": "rss",
                "original_urls": [],
                "public_ai": None,
                "title": "example",
                "transport": None,
            }
        ],
    )


class CurrentProblem(WireModel):
    model_config = ConfigDict(extra="forbid")
    affected: list[AffectedResource]
    code: ProblemCode
    consequence: StrictStr = Field(
        ...,
        description="Current domain consequence, preserved independently of diagnostic details. No page or navigation instruction.",
    )
    created_at: Timestamp | None = Field(
        ..., description="Creation time, or null when the original time is unknown."
    )
    id: OpaqueId
    message: StrictStr
    recovery: list[RecoveryIntent]
    state: Literal["current"]
    title: StrictStr = Field(
        ...,
        description="Human-readable subject explanation; clients branch on code, not this text.",
    )


class ExistingFeedVerification(WireModel):
    model_config = ConfigDict(extra="forbid")
    existing_feed: SubscriptionFeed
    state: Literal["existing"]


class FeedSettingsSnapshot(WireModel):
    model_config = ConfigDict(extra="forbid")
    activity: FeedActivity | None = None
    effective: EffectiveSettingsValues
    feed: SubscriptionFeed
    overrides: StoredOverrides
    owner: OpaqueId
    scope: Literal["feed"]


class FeedVerification(RootModel[NewFeedVerification | ExistingFeedVerification]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: NewFeedVerification | ExistingFeedVerification = Field(
        ...,
        discriminator="state",
        examples=[
            {
                "candidate": {
                    "kind": "rss",
                    "title": "example",
                    "url": "https://example.test/post/1",
                },
                "state": "new",
                "verification": "example",
            }
        ],
    )


class NavigationFeed(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=0, le=9007199254740991)
    feed: SubscriptionFeed
    has_unviewed: StrictBool = Field(
        ...,
        description="True while any known publication in this feed is not viewed in Oko, including hidden, loading and unavailable publications. Independent of the visible count and Telegram read state.",
    )


class Problem(RootModel[CurrentProblem | RetryingProblem]):
    model_config = ConfigDict(allow_inf_nan=False)
    root: CurrentProblem | RetryingProblem = Field(
        ...,
        examples=[
            {
                "affected": [],
                "code": "processor_not_configured",
                "consequence": "The saved publication remains available.",
                "created_at": "2026-10-15T10:00:00Z",
                "id": "example",
                "message": "example",
                "recovery": [],
                "state": "current",
                "title": "Publication processing is waiting",
            }
        ],
    )


class ProblemSnapshot(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=0, le=9007199254740991)
    current: list[Problem]
    updated_at: Timestamp


class ReadingComposition(WireModel):
    model_config = ConfigDict(extra="forbid")
    count: StrictInt = Field(..., ge=0, le=9007199254740991)
    feeds: list[NavigationFeed]
    folders: list[ReadingFolder]


class RuntimeStatus(WireModel):
    model_config = ConfigDict(extra="forbid")
    api_version: StrictStr = Field(..., pattern="^\\d+\\.\\d+\\.\\d+$")
    diagnostic_count: StrictInt = Field(..., ge=0, le=9007199254740991)
    diagnostic_persistence_error: StrictStr | None
    initial_histories: list[FeedHistoryState]
    lifetime: ExplicitLifetimePolicy
    problems: ProblemSnapshot
    ready_sources: StrictInt = Field(..., ge=0, le=9007199254740991)
    runtime_state: Literal["running", "disabled", "stopping", "stopped", "unavailable"]
    sources: list[SourceState]
    total_sources: StrictInt = Field(..., ge=0, le=9007199254740991)
    work: list[WorkEntry]
    work_allowed: StrictBool
    youtube: YouTubeState


class SubscriptionCatalog(WireModel):
    model_config = ConfigDict(extra="forbid")
    feeds: list[SubscriptionFeed]
    folders: list[SubscriptionFolder]


class EffectiveSettingsSnapshot(
    RootModel[OkoSettingsSnapshot | FolderSettingsSnapshot | FeedSettingsSnapshot]
):
    model_config = ConfigDict(allow_inf_nan=False)
    root: OkoSettingsSnapshot | FolderSettingsSnapshot | FeedSettingsSnapshot = Field(
        ...,
        discriminator="scope",
        examples=[
            {
                "effective": {
                    "filter_enabled": {"origin": {"scope": "default"}, "value": False},
                    "originals": {"origin": {"scope": "default"}, "value": False},
                    "processor": {"origin": {"scope": "default"}, "value": "codex"},
                    "prompt_filters": {
                        "origin": {"scope": "default"},
                        "value": "example",
                    },
                    "prompt_theses": {
                        "origin": {"scope": "default"},
                        "value": "example",
                    },
                    "theses": {"origin": {"scope": "default"}, "value": False},
                },
                "overrides": {},
                "owner": "global",
                "scope": "oko",
            }
        ],
    )
