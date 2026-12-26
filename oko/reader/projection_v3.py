"""Project validated domain snapshots into the canonical v3 HTTP models."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from oko.domain.reader import WorkSummary

from oko.reader import snapshots as facts
from oko.reader.generated import models as wire


def timestamp(value: float) -> wire.Timestamp:
    return wire.Timestamp(datetime.fromtimestamp(value, UTC).isoformat().replace('+00:00', 'Z'))


def affected(value: facts.ProblemObject) -> wire.AffectedResource:
    if value.kind == 'material':
        return wire.AffectedResource(wire.MaterialResource(kind='material', material_id=wire.OpaqueId(value.id)))
    if value.kind == 'feed':
        return wire.AffectedResource(wire.FeedResource(kind='feed', feed_id=wire.OpaqueId(value.id)))
    return wire.AffectedResource(wire.RuntimeResource(kind='runtime'))


def producer_code(raw: str, kind: str) -> str:
    known = {
        'codex-choice': 'processor_not_configured',
        'processor-config': 'processor_not_configured',
        'ai-permission': 'public_ai_not_allowed',
        'material-read-failed': 'material_read_failed',
        'material-save-failed': 'material_save_failed',
        'material-incomplete': 'material_incomplete',
        'youtube-admission': 'youtube_rate_limited',
        'storage-unavailable': 'storage_unavailable',
    }
    if raw in known:
        return known[raw]
    return {
        'filter': 'processing_failed',
        'theses': 'processing_failed',
    }.get(kind, 'source_unavailable')


def problem(
    value: facts.Problem,
    material_feeds: dict[str, str] | None = None,
    forgotten: set[str] | None = None,
) -> wire.Problem:
    resources = [affected(obj) for obj in value.objects]
    recovery: list[wire.RecoveryIntent] = []
    kind = value.operation.removeprefix('producer:')
    code = producer_code(value.code, kind)
    materials = [r.root.material_id for r in resources if isinstance(r.root, wire.MaterialResource)]
    feeds = [r.root.feed_id.root for r in resources if isinstance(r.root, wire.FeedResource)]
    feeds += [(material_feeds or {})[m.root] for m in materials if m.root in (material_feeds or {})]
    if code == 'processor_not_configured':
        processor = wire.ProcessorId('codex' if value.code == 'codex-choice' else 'llamacpp')
        resources = [wire.AffectedResource(wire.ProcessorResource(kind='processor', processor_id=processor))]
        recovery.append(
            wire.RecoveryIntent(wire.RecoveryConfigureProcessor(kind='configure_processor', processor_id=processor))
        )
    elif code == 'public_ai_not_allowed':
        for feed in sorted(set(feeds)):
            recovery.append(
                wire.RecoveryIntent(
                    wire.RecoveryChangeSetting(
                        kind='change_setting',
                        target=wire.SettingsTarget(wire.FeedSettingsTarget(scope='feed', owner=wire.OpaqueId(feed))),
                        keys=[wire.SettingKey('processor')],
                    )
                )
            )
    elif code != 'storage_unavailable':
        if materials:
            intent = (
                'inspect_materials'
                if code == 'youtube_rate_limited'
                else 'retry_theses'
                if kind == 'theses'
                else 'retry_filter'
                if kind == 'filter'
                else 'retry_material'
            )
            recovery.append(wire.RecoveryIntent.model_validate(dict(kind=intent, material_ids=materials)))
        elif feeds and code == 'source_unavailable':
            for feed in sorted(set(feeds)):
                recovery.append(
                    wire.RecoveryIntent(
                        wire.RecoveryRetryCollection(
                            kind='retry_collection',
                            target=wire.CollectionTarget(
                                wire.FeedCollectionTarget(scope='feed', feed_id=wire.OpaqueId(feed))
                            ),
                        )
                    )
                )
    if forgotten:
        resources = [
            resource
            for resource in resources
            if not isinstance(resource.root, wire.MaterialResource) or resource.root.material_id.root not in forgotten
        ]
        retained: list[wire.RecoveryIntent] = []
        for recommendation in recovery:
            target = recommendation.root
            if isinstance(
                target,
                wire.RecoveryMaterials,
            ):
                ids = [identity for identity in target.material_ids if identity.root not in forgotten]
                if ids:
                    retained.append(wire.RecoveryIntent(target.model_copy(update={'material_ids': ids})))
            else:
                retained.append(recommendation)
        recovery = retained
    data = dict(
        id=value.id,
        code=code,
        title=value.title,
        message=value.reason if isinstance(value.reason, str) and value.reason else value.next_step,
        consequence=value.consequence,
        affected=resources,
        recovery=recovery,
        created_at=timestamp(value.created_at) if value.created_at is not None else None,
        state=value.state,
    )
    if value.state == 'retrying':
        data['retry_at'] = timestamp(value.next_at) if value.next_at else None
    return wire.Problem.model_validate(data)


def problems(
    value: facts.ProblemSnapshot,
    material_feeds: dict[str, str] | None = None,
    forgotten: set[str] | None = None,
) -> wire.ProblemSnapshot:
    current = [problem(entry, material_feeds, forgotten) for entry in value.current]
    return wire.ProblemSnapshot(current=current, count=len(current), updated_at=timestamp(value.updated_at))


def work(jobs: list['WorkSummary']) -> list[wire.WorkEntry]:
    result: list[wire.WorkEntry] = []
    for job in jobs:
        progress = wire.WorkProgress(completed=0, total=wire.Total(job.count))
        feed = wire.OpaqueId(job.feed) if job.feed else None
        if job.status == 'pending' and job.error_code:
            code = producer_code(job.error_code, job.kind)
            reason: Literal['processor_not_configured', 'public_ai_not_allowed', 'retry_scheduled'] = (
                'processor_not_configured'
                if code == 'processor_not_configured'
                else 'public_ai_not_allowed'
                if code == 'public_ai_not_allowed'
                else 'retry_scheduled'
            )
            result.append(
                wire.WorkEntry(
                    wire.WorkWaiting(
                        phase='waiting',
                        reason=wire.WaitingReason(reason),
                        retry_at=timestamp(job.retry_at)
                        if job.retry_at and reason != 'public_ai_not_allowed'
                        else None,
                    )
                )
            )
        elif job.kind in ('theses', 'filter'):
            result.append(
                wire.WorkEntry(
                    wire.WorkProcessing(
                        phase='processing', operation='filter' if job.kind == 'filter' else 'theses', progress=progress
                    )
                )
            )
        else:
            result.append(wire.WorkEntry(wire.WorkCollecting(phase='collecting', feed_id=feed, progress=progress)))
    return result or [wire.WorkEntry(wire.WorkIdle(phase='idle'))]


def youtube(value: facts.YouTube | None) -> wire.YouTubeState:
    if value is None:
        return wire.YouTubeState(
            mode='direct',
            address='',
            has_password=False,
            has_username=False,
            admission='ready',
            retry_at=None,
            strikes=wire.Strikes(0),
            reason=None,
        )
    return wire.YouTubeState(
        mode=value.mode,
        address=value.address,
        has_password=value.has_password,
        has_username=value.has_username,
        admission='paused' if value.paused else 'waiting' if value.next_at or value.time_unknown else 'ready',
        retry_at=timestamp(value.next_at) if value.next_at else None,
        strikes=wire.Strikes(value.strikes) if value.strikes is not None else None,
        reason=wire.WaitingReason('youtube_rate_limited') if value.reason else None,
    )


def history(value: facts.InitialHistoryStatus) -> wire.FeedHistoryState:
    count = value.count_text or (str(value.count) if value.count is not None else None)
    if count is None:
        raise ValueError('Count selection lacks exact count')
    selection = wire.HistoryCountSelection(mode='count', count=wire.PositiveDecimal(count))
    progress = wire.HistoryProgress(
        loaded=value.loaded,
        viewed=value.viewed,
        incomplete=value.incomplete,
        stop_reason=wire.HistoryStopReason.model_validate(value.stop_reason)
        if isinstance(value.stop_reason, str)
        else None,
        available=value.available,
        retrying=value.retrying,
        unavailable=value.unavailable,
        requests=value.requests if isinstance(value.requests, int) else 0,
        errors=[
            wire.HistoryItemFailure(
                material_id=wire.OpaqueId(error.item), code='source_unavailable', message=error.message
            )
            for error in value.errors
        ],
        scan_complete=value.scan_complete,
        manifest_complete=value.frozen,
        warnings=value.warnings if isinstance(value.warnings, list) else [],
        discovery_problem=wire.HistoryDiscoveryProblem(
            code=wire.WaitingReason('source_unavailable'),
            message=value.discovery_error,
            retry_at=timestamp(value.discovery_retry_at)
            if isinstance(value.discovery_retry_at, float) and value.discovery_retry_at
            else None,
        )
        if isinstance(value.discovery_error, str) and value.discovery_error
        else None,
    )
    state: wire.HistoryNotStarted | wire.HistoryCancelled | wire.HistoryRun | wire.HistoryPaused | wire.HistoryWaiting
    run = value.run if isinstance(value.run, str) and value.run else 'initial'
    if value.state == 'pending' and not value.paused and not (isinstance(value.run, str) and value.run):
        state = wire.HistoryNotStarted(state='not_started', selection=selection, progress=progress)
    elif value.state == 'cancelled':
        state = wire.HistoryCancelled(
            state='cancelled', outcome='cancelled', run=run, selection=selection, progress=progress
        )
    elif value.state == 'done':
        state = wire.HistoryRun(state='complete', run=run, selection=selection, progress=progress)
    elif value.paused:
        state = wire.HistoryPaused(
            state='paused',
            paused_phase='waiting'
            if value.waiting is True
            else 'fetching'
            if value.frozen
            else 'discovering'
            if (isinstance(value.run, str) and value.run)
            or value.available
            or (isinstance(value.requests, int) and value.requests)
            else 'not_started',
            run=run,
            selection=selection,
            progress=progress,
        )
    elif value.state == 'waiting':
        state = wire.HistoryWaiting(
            state='waiting',
            reason=wire.WaitingReason('retry_scheduled'),
            retry_at=timestamp(value.discovery_retry_at)
            if isinstance(value.discovery_retry_at, float) and value.discovery_retry_at
            else None,
            run=run,
            selection=selection,
            progress=progress,
        )
    elif value.frozen:
        state = wire.HistoryRun(state='fetching', run=run, selection=selection, progress=progress)
    else:
        state = wire.HistoryRun(state='discovering', run=run, selection=selection, progress=progress)
    return wire.FeedHistoryState(feed_id=wire.OpaqueId(value.feed_id), history=wire.HistoryState(state))


def telegram_access(value: facts.SubscriptionFeed, binding: dict[str, object] | None) -> wire.TelegramAccess:
    """Publication source identity without subscription/history presentation."""
    if binding and binding['kind'] == 'web':
        return wire.TelegramAccess.model_validate(binding)
    if binding and binding['kind'] == 'unconfigured':
        return wire.TelegramAccess.model_validate(binding)
    return wire.TelegramAccess(
        wire.TelegramUnconfiguredAccess(
            kind='unconfigured', source_locator=value.identity if isinstance(value.identity, str) else value.id
        )
    )


def subscription(value: facts.SubscriptionFeed, binding: dict[str, object] | None = None) -> wire.SubscriptionFeed:
    data = value.model_dump(exclude_unset=True)
    data['history'] = (
        history(
            facts.InitialHistoryStatus.model_validate(dict(value.initial_history.model_dump(), feed_id=value.id))
        ).history.model_dump(mode='json')
        if isinstance(value.initial_history, facts.History)
        else wire.HistoryState(wire.HistoryAbsent(state='absent')).model_dump(mode='json')
    )
    data.pop('initial_history', None)
    data['connection'] = 'ready' if data.get('connection') == 'connected' else data.get('connection', 'unavailable')
    if value.kind == 'telegram':
        if binding and binding['kind'] == 'web':
            data['access'] = telegram_access(value, binding).model_dump(mode='json')
        else:
            data['connection'] = 'needs_connection'
            data['access'] = telegram_access(value, binding).model_dump(mode='json')
        data.pop('transport', None)
    for key in (
        'telegram_peer',
        'telegram_topic',
        'telegram_username',
    ):
        data.pop(key, None)
    return wire.SubscriptionFeed.model_validate(data)


def codex(value: facts.CodexState) -> wire.CodexProcessorState:
    data = value.model_dump(exclude_unset=True)
    availability = {key: data.get(key) for key in ('local', 'version')}
    availability.update(
        auth=data.get('auth', 'unchecked'),
        limits_checked=value.limits_checked,
        quota_windows=[
            {
                'used_percent': row.used_percent,
                'resets_at': timestamp(row.resets_at).model_dump(mode='json')
                if isinstance(row.resets_at, (int, float))
                else None,
            }
            for row in value.quota_windows
        ]
        if isinstance(value.quota_windows, list)
        else [],
    )
    if value.available:
        availability['state'] = 'available'
    else:
        availability.update(
            state='unavailable',
            reason='not_authenticated' if data.get('auth') == 'missing' else 'unavailable',
            message=value.reason,
        )
        if availability['auth'] not in ('unknown', 'missing', 'chatgpt', 'api_key', 'unchecked'):
            availability['auth'] = 'unknown'
    return wire.CodexProcessorState(
        configuration=wire.CodexConfiguration.model_validate(value.config.model_dump()) if value.config else None,
        availability=wire.CodexAvailability.model_validate(availability),
    )


def diagnostic(value: facts.DiagnosticEntry) -> wire.DiagnosticEntry:
    data = value.model_dump()
    data.setdefault('material_ids', [])
    for old, new in (('first_time', 'first_at'), ('last_time', 'last_at')):
        parsed = datetime.fromisoformat(data.pop(old))
        data[new] = (parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)).isoformat()
    return wire.DiagnosticEntry.model_validate(data)
