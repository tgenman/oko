import {useState, type ReactNode} from 'react';
import {mountSurface} from '../renderer';
import type {
  AffectedResource,
  Problem,
  ProblemSnapshot,
  RecoveryIntent,
  RuntimeStatus,
  StatusSummary,
} from '../api/generated/types.gen';
import type {ReaderActions, VisibleProblem} from './actions';
import {problemConsequence, problemTitle, recoveryLabel, section, workText, isNavigation} from './recovery';
type Options = {
  onOpen?(): void;
  onSummary?(value: StatusSummary | undefined, count: number, online: boolean | null, stopped: boolean): void;
  debug: {show(open: boolean): void};
  actions: ReaderActions;
  onSettings(target: RecoveryIntent | AffectedResource, trigger: HTMLElement): Promise<void>;
  onMaterial(id: string): void;
  onRetry(target: RecoveryIntent, problem: Problem): Promise<void>;
  onRefresh(): void;
  onAvailability?(available: boolean): void;
  resourceName?(resource: AffectedResource): string | undefined;
};
const sections = [
  ['action', 'Action Required'],
  ['wait', 'Waiting and In Progress'],
  ['object', 'Item and Feed Problems'],
] as const;
const empty: ProblemSnapshot = {current: [], recent: [], count: 0, updated_at: new Date(0).toISOString()};
const byId = (id: string) => document.getElementById(id)!;
function resourceLabel(resource: AffectedResource): string {
  switch (resource.kind) {
    case 'material':
      return 'Item';
    case 'feed':
      return 'Feed Settings';
    case 'folder':
      return 'Folder Settings';
    case 'processor':
      return resource.processor_id;
    case 'telegram_profile':
      return 'Telegram Profile';
    case 'settings':
      return 'Oko Settings';
    default:
      return 'Oko Status';
  }
}
function resourceKey(r: AffectedResource): string {
  switch (r.kind) {
    case 'material':
      return 'material:' + r.material_id;
    case 'feed':
      return 'feed:' + r.feed_id;
    case 'folder':
      return 'folder:' + r.folder_id;
    case 'processor':
      return 'processor:' + r.processor_id;
    case 'telegram_profile':
      return 'telegram_profile:' + r.role;
    case 'settings':
      return 'settings:' + r.target.scope + '/' + r.target.owner;
    case 'problem':
      return 'problem:' + r.problem_id;
    case 'command':
      return 'command:' + r.command_id;
    case 'runtime':
      return 'runtime';
  }
}
function Card({
  problem,
  disabled,
  onAction,
  onResource,
  onDisclosure,
  resourceName,
  commandsAllowed,
}: {
  problem: VisibleProblem;
  disabled: boolean;
  onAction(target: RecoveryIntent, trigger: HTMLElement): void;
  onResource(target: AffectedResource, trigger: HTMLElement): void;
  onDisclosure(open: boolean): void;
  resourceName?(resource: AffectedResource): string | undefined;
  commandsAllowed: boolean;
}) {
  const [expanded, setExpanded] = useState(false),
    finished = problem.state === 'finished',
    bucket = section(problem);
  const consequence = problemConsequence(problem);
  const tag =
    problem.saved === false
      ? 'Not Saved'
      : finished
        ? problem.outcome === 'irrelevant'
          ? 'No Longer Relevant'
          : 'Resolved'
        : problem.state === 'retrying'
          ? 'Retrying…'
          : '';
  return (
    <div
      className={'status-problem' + (finished ? ' status-finished' : '')}
      data-problem-id={problem.id}
      data-section={bucket}
    >
      <span className="status-icon" aria-hidden="true">
        {finished ? '✓' : bucket === 'wait' ? '◷' : '!'}
      </span>
      <div className="status-problem-content">
        <small className="status-tag" hidden={!tag}>
          {tag}
        </small>
        <h3>{problemTitle(problem)}</h3>
        <p className="status-next">
          {problem.created_at ? (
            <time dateTime={problem.created_at}>
              {new Date(problem.created_at).toLocaleString([], {
                year: 'numeric',
                month: '2-digit',
                day: '2-digit',
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
              })}
            </time>
          ) : (
            'Time unknown'
          )}
        </p>
        <p>{consequence}</p>
        <p className="status-next">
          {problem.code === 'job_target_unknown'
            ? 'Check the diagnostic journal.'
            : problem.code === 'command_outcome_unknown'
              ? 'This action is not retried automatically.'
              : finished
                ? ''
                : problem.recovery.length
                  ? 'Choose a recovery action.'
                  : 'State is saved; bindings are not changed automatically.'}
          {'retry_at' in problem && problem.retry_at
            ? ' · ' + new Date(problem.retry_at).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})
            : ''}
        </p>
        {!finished &&
          problem.recovery
            .filter((intent) => intent.kind !== 'configure_telegram_profile')
            .map((intent, index) => (
              <button
                key={index}
                className="status-action"
                disabled={
                  disabled ||
                  problem.state === 'retrying' ||
                  (!commandsAllowed && (!isNavigation(intent) || intent.kind === 'connect_source'))
                }
                onClick={(event) => {
                  if (intent.kind === 'inspect_materials') {
                    setExpanded(true);
                    onDisclosure(true);
                  } else onAction(intent, event.currentTarget);
                }}
              >
                {recoveryLabel(intent)}
              </button>
            ))}
        <details
          className="status-details"
          open={expanded}
          onToggle={(event) => {
            const open = event.currentTarget.open;
            if (open !== expanded) {
              setExpanded(open);
              onDisclosure(open);
            }
          }}
        >
          <summary>Details</summary>
          <p>{problem.message}</p>
          {consequence !== problem.consequence && <p>{problem.consequence}</p>}
          <div>
            {problem.affected.map((resource) => (
              <button
                key={resourceKey(resource)}
                data-resource-key={resourceKey(resource)}
                className="status-object"
                disabled={disabled || ['runtime', 'problem', 'command', 'telegram_profile'].includes(resource.kind)}
                onClick={(event) => onResource(resource, event.currentTarget)}
              >
                {resourceName?.(resource) || resourceLabel(resource)}
              </button>
            ))}
          </div>
        </details>
      </div>
    </div>
  );
}
function Recent({count, children}: {count: number; children: ReactNode}) {
  const [open, setOpen] = useState(false);
  return (
    <details
      className="status-recent"
      hidden={!count}
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>Recently Completed · {count}</summary>
      <div>{children}</div>
    </details>
  );
}
export function createStatusPanel({
  debug,
  actions,
  onSettings,
  onMaterial,
  onRetry,
  onRefresh,
  onAvailability,
  resourceName,
  onOpen,
  onSummary,
}: Options) {
  const panel = byId('status-panel'),
    toggle = byId('status-toggle'),
    body = byId('status-body');
  const dismissed = new Set<string>(),
    deleted = new Set<string>(),
    disclosed = new Set<string>(),
    owners = new Map<string, string>();
  let snapshot = empty,
    online: boolean | null = null,
    stopped = false,
    commandsAllowed = false,
    opener: HTMLElement | null = null,
    work = '';
  let summaryState: StatusSummary | undefined,
    detailError = '',
    observedAt = 0;
  byId('status-journal').append(byId('debug-panel'));
  panel.setAttribute('role', 'complementary');
  function close(restore = true) {
    panel.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    debug.show(false);
    if (restore && opener?.isConnected) opener.focus({preventScroll: true});
  }
  function material(id: string) {
    close(false);
    onMaterial(id);
  }
  async function act(target: RecoveryIntent, problem: Problem, trigger: HTMLElement) {
    if (
      ['configure_processor', 'configure_telegram_profile', 'change_setting', 'connect_source'].includes(target.kind)
    ) {
      await onSettings(target, trigger);
      document.querySelector('dialog[open]')?.addEventListener(
        'close',
        () => {
          if (!panel.hidden) byId('status-close').focus();
        },
        {once: true},
      );
    } else
      try {
        await onRetry(target, problem);
      } catch {
        /* The command owner tracks its outcome. */
      }
  }
  function resource(target: AffectedResource, trigger: HTMLElement) {
    if (target.kind === 'material') material(target.material_id);
    else void onSettings(target, trigger);
  }
  function statePage() {
    body.hidden = false;
    byId('status-journal').hidden = true;
    byId('status-journal-back').hidden = true;
    debug.show(false);
  }
  function journal() {
    body.hidden = true;
    byId('status-journal').hidden = false;
    byId('status-journal-back').hidden = false;
    debug.show(true);
    byId('status-journal-back').focus();
  }
  function render() {
    const shown = actions.merge(snapshot);
    const count = summaryState
      ? new Set([
          ...summaryState.problems.filter((p) => !dismissed.has(p.id)).map((p) => p.id),
          ...actions.merge(empty).current.map((p) => p.id),
        ]).size
      : shown.count;
    const all = [...shown.current, ...shown.recent],
      wanted = new Set(all.map((p) => p.id));
    for (const id of owners.keys())
      if (!wanted.has(id)) {
        owners.delete(id);
        disclosed.delete(id);
      }
    for (const p of all) {
      const previous = owners.get(p.id),
        held = p.state === 'finished' && disclosed.has(p.id) && previous && previous !== 'recent';
      owners.set(p.id, held ? previous : p.state === 'finished' ? 'recent' : section(p));
    }
    const grouped = (key: string) =>
      [...owners.keys()].flatMap((id) => {
        const p = all.find((p) => p.id === id);
        return owners.get(id) === key && p ? [p] : [];
      });
    onSummary?.(summaryState, count, online, stopped);
    mountSurface(toggle, <>{stopped ? 'Oko stopped' : !online ? 'No connection to Oko' : `Problems · ${count}`}</>);
    toggle.classList.toggle('has-problems', count > 0 || !online);
    mountSurface(
      byId('status-summary'),
      <>
        {stopped
          ? 'Oko stopped'
          : !online
            ? 'Last Known Status'
            : count
              ? `Needs attention: ${count}`
              : 'No problems · ready to read'}
      </>,
    );
    byId('status-connection').hidden = Boolean(online) || stopped;
    mountSurface(
      byId('status-connection'),
      <>
        <p>
          {observedAt || Date.parse(snapshot.updated_at)
            ? 'No connection to Oko · Status may be outdated. Last updated: ' +
              new Date(observedAt || snapshot.updated_at).toLocaleTimeString()
            : 'Oko status unknown. Waiting for the first response.'}
        </p>
        <button id="status-check-connection" onClick={onRefresh}>
          Check Connection
        </button>
      </>,
    );
    onAvailability?.(!stopped && Boolean(online) && commandsAllowed);
    const cards = (key: string) =>
      grouped(key).map((problem) => (
        <Card
          key={problem.id}
          problem={problem}
          disabled={stopped || !online}
          resourceName={resourceName}
          commandsAllowed={commandsAllowed}
          onResource={resource}
          onAction={(intent, trigger) => {
            void act(intent, problem, trigger);
          }}
          onDisclosure={(open) => {
            if (open) disclosed.add(problem.id);
            else {
              disclosed.delete(problem.id);
              if (problem.state === 'finished') render();
            }
          }}
        />
      ));
    const recent = grouped('recent');
    mountSurface(
      body,
      <>
        <div className="status-empty" hidden={!online || stopped || count !== 0}>
          <div className="status-check">✓</div>
          <h3>All Clear</h3>
          <p>Nothing needs your attention right now.</p>
        </div>
        {sections.map(([key, label]) => (
          <div key={key} className="status-group" hidden={!grouped(key).length && !(key === 'wait' && work)}>
            <h3>{label}</h3>
            <div>{cards(key)}</div>
            {key === 'wait' && <p className="status-work">{work}</p>}
          </div>
        ))}
        <p role="status" hidden={!detailError}>
          {detailError}
        </p>
        <Recent count={recent.length}>{cards('recent')}</Recent>
        <button id="status-journal-open" className="status-journal-button" onClick={journal}>
          Diagnostic Journal
        </button>
      </>,
    );
  }
  function open(trigger = toggle) {
    onOpen?.();
    statePage();
    opener = trigger;
    detailError = '';
    panel.hidden = false;
    toggle.setAttribute('aria-expanded', 'true');
    const current = actions
      .merge(snapshot)
      .current.slice()
      .sort(
        (a, b) =>
          (b.created_at ? Date.parse(b.created_at) : -Infinity) - (a.created_at ? Date.parse(a.created_at) : -Infinity),
      );
    const previous = new Map(owners);
    owners.clear();
    for (const p of current) owners.set(p.id, previous.get(p.id) || section(p));
    for (const [id, owner] of previous) if (!owners.has(id)) owners.set(id, owner);
    render();
    byId('status-close').focus();
    onRefresh();
  }
  byId('status-journal-back').onclick = () => {
    statePage();
    byId('status-journal-open').focus();
  };
  toggle.onclick = () => {
    if (panel.hidden) {
      statePage();
      open();
    } else close();
  };
  byId('status-close').onclick = () => close();
  document.addEventListener('keydown', (event) => {
    if (panel.hidden || document.querySelector('dialog[open]')) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      close();
    }
  });
  const header = document.querySelector('header')!;
  new ResizeObserver(() =>
    panel.style.setProperty('--reader-header-height', header.getBoundingClientRect().height + 'px'),
  ).observe(header);
  function prune(p: Problem): Problem {
    const affected = p.affected.filter((r) => r.kind !== 'material' || !deleted.has(r.material_id));
    const recovery = p.recovery.flatMap<RecoveryIntent>((r) => {
      if (!('material_ids' in r)) return [r];
      const material_ids = r.material_ids.filter((id) => !deleted.has(id));
      return material_ids.length ? [{...r, material_ids}] : [];
    });
    if (p.affected.length && !affected.length)
      return {
        ...p,
        affected,
        recovery: [],
        state: 'finished',
        finished_at: new Date().toISOString(),
        outcome: 'irrelevant',
      };
    return {...p, affected, recovery};
  }
  render();
  return {
    reset() {
      snapshot = empty;
      summaryState = undefined;
      detailError = '';
      observedAt = 0;
      deleted.clear();
      dismissed.clear();
      disclosed.clear();
      owners.clear();
      commandsAllowed = false;
      online = null;
      render();
    },
    isOpen: () => !panel.hidden,
    summary(value: StatusSummary) {
      summaryState = value;
      observedAt = Date.now();
      online = true;
      commandsAllowed = value.work_allowed;
      render();
    },
    detailsFailed(message: string) {
      detailError = 'Could not refresh details: ' + message;
      render();
    },
    open,
    close: () => close(false),
    redraw: render,
    forgetMaterials(ids: string[]) {
      for (const p of snapshot.current)
        if (
          p.affected.length &&
          p.affected.every((r) => r.kind === 'material' && (ids.includes(r.material_id) || deleted.has(r.material_id)))
        )
          dismissed.add(p.id);
      actions.forgetMaterials(ids);
      ids.forEach((id) => deleted.add(id));
      const current = snapshot.current
        .map(prune)
        .filter((p): p is ProblemSnapshot['current'][number] => p.state !== 'finished');
      snapshot = {
        ...snapshot,
        current,
        recent: snapshot.recent.map((p) => ({
          ...p,
          affected: p.affected.filter((r) => r.kind !== 'material' || !deleted.has(r.material_id)),
        })),
        count: current.length,
      };
      render();
    },
    discardDraft: (path: string, field: string, _method?: string) => actions.discard(path, field, snapshot),
    update(value: ProblemSnapshot, state: RuntimeStatus) {
      detailError = '';
      const current = value.current
        .map(prune)
        .filter((p): p is ProblemSnapshot['current'][number] => p.state !== 'finished');
      snapshot = {...value, current, count: current.length};
      work = workText(state);
      if (work === 'Done') work = '';
      render();
    },
    unavailable() {
      online = false;
      render();
    },
    stop() {
      stopped = true;
      render();
    },
    refresh: onRefresh,
  };
}
