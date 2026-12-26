import {createAdminPage} from './admin/page';
import {createCollectionPanel} from './status/collection';
import {createReadingCoordination} from './reading/coordination';
import {createMenus} from './settings/menus';
import {createDebugPanel, reportError} from './status/debug';
import {createTransport} from './api/transport';
import {createStatusPanel} from './status/panel';
import {createReaderApi} from './api/reader';
import {browserFetch} from './browser-auth';
import {initializeReaderShell, mountSurface, setRenderReporter, disposeReaderShell} from './renderer';

import {useState} from 'react';
import {ReaderShell} from './shell';
import {errorMessage} from './api/errors';
import {retryMaterial, retryTheses, retryFilter} from './api/generated/sdk.gen';
initializeReaderShell(<ReaderShell />);
const admin = createAdminPage();
const token = new URLSearchParams(location.hash.slice(1)).get('token');
const fetchReader = browserFetch(window.fetch.bind(window), location.origin, () => {
  reading?.stopAccess();
  disposeReaderShell();
});
const transport = createTransport({fetch: fetchReader, token, origin: location.origin});
const readerApi = createReaderApi({
  fetch: fetchReader,
  token,
  origin: location.origin,
  onWriteFailure: (error, uncertain) => {
    const message = errorMessage(error);
    if (uncertain) {
      showFailure(message);
      void reading.changed().catch((error) => reportError(error, 'Reader refresh'));
      void menus.reload().catch((error) => reportError(error, 'Settings refresh'));
    } else {
      window.setTimeout(() => {
        if (!shownInPlace(message)) showFailure(message);
      }, 100);
    }
  },
  onError: (error, source) => reportError(error, source, true),
});
// The form that sent the command reports its own rejection. The notice covers
// commands without a form and forms closed while the request was in flight.
const shownInPlace = (message: string) =>
  [...document.querySelectorAll('[role="status"], [role="alert"]')].some(
    (node) => node.textContent?.includes(message) && node.checkVisibility(),
  );
function showFailure(message: string) {
  document.querySelector('.reader-failure')?.remove();
  const notice = document.createElement('div');
  notice.className = 'reader-failure';
  notice.setAttribute('role', 'alert');
  notice.popover = 'manual';
  notice.append(message);
  const close = document.createElement('button');
  close.type = 'button';
  close.textContent = 'Dismiss';
  close.onclick = () => notice.remove();
  notice.append(close);
  document.body.append(notice);
  if (typeof notice.showPopover === 'function') notice.showPopover();
  window.setTimeout(() => notice.remove(), 12000);
}
const debug = createDebugPanel({token, readerApi});
setRenderReporter(reportError);
const byId = (id: string): HTMLElement => {
  const node = document.getElementById(id);
  if (!node) throw new Error('Missing reader element: ' + id);
  return node;
};
const button = (id: string) => byId(id) as HTMLButtonElement;
const collectionPanel = createCollectionPanel(readerApi, byId('progress'));
const progress = (text: string) => {
  collectionPanel.notice(text);
};
let commandsAvailable = false;
let powerEnabled = true,
  powerAvailable = false;
const commandHosts = new Map<string, HTMLElement>();
let reading: ReturnType<typeof createReadingCoordination>;
let statusPanel: ReturnType<typeof createStatusPanel>;
const menus = createMenus({
  readerApi,
  fetchMedia: transport.media,
  onChanged: () => {
    void reading.changed();
  },
});
statusPanel = createStatusPanel({
  debug,
  onOpen: () => admin.showAdmin(),
  onSummary: admin.update,
  resourceName: (resource) => reading.resourceName(resource),
  onAvailability: (available) => {
    commandsAvailable = available;
    renderCommands();
  },
  onSettings: (target, trigger) => menus.openStatus(target, trigger),
  onMaterial: (id) => {
    admin.showReader();
    reading.openMaterial(id);
  },
  onRetry: async (target) => {
    if (target.kind === 'retry_collection') await readerApi.collect(target.target);
    else if ('material_ids' in target) {
      for (const id of target.material_ids) {
        const options = {client: readerApi.client, path: {item: id}};
        if (target.kind === 'retry_material') await retryMaterial(options);
        else if (target.kind === 'retry_theses') await retryTheses(options);
        else if (target.kind === 'retry_filter') await retryFilter(options);
      }
    }
    reading.refresh();
  },
  onRefresh: () => reading.refresh(),
});

reading = createReadingCoordination({
  readerApi,
  fetchMedia: transport.media,
  debug,
  menus,
  statusPanel,
  progress,
  onCollectionPoll: () => {
    void collectionPanel.refresh();
  },
  onPowerState: (enabled, available) => {
    if (available) powerEnabled = enabled;
    powerAvailable = available;
    renderCommands();
  },
  onStopped: () => {
    powerAvailable = false;
    button('stop').disabled = true;
    button('collect').disabled = true;
    button('folder-viewed').disabled = true;
  },
});

function Command({
  id,
  label,
  run,
  disabled,
}: {
  id: string;
  label: string;
  run: () => Promise<unknown>;
  disabled: boolean;
}) {
  const [message, setMessage] = useState(''),
    [busy, setBusy] = useState('');
  return (
    <>
      <button
        id={id}
        type="button"
        data-power={id === 'stop' ? (label === 'Start' ? 'start' : 'stop') : undefined}
        disabled={disabled || Boolean(busy)}
        onClick={async () => {
          setMessage('');
          setBusy(id === 'stop' ? (label === 'Start' ? 'Starting…' : 'Stopping…') : 'Refreshing…');
          try {
            await run();
          } catch (error) {
            reportError(error, 'Oko interface');
            setMessage(errorMessage(error));
          } finally {
            setBusy('');
          }
        }}
      >
        <span className="reader-action-icon" aria-hidden="true">
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.7"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            {id === 'collect' ? (
              <path d="M20 7v5h-5M4 17v-5h5M19 12a7 7 0 0 0-12-5L4 10m16 4-3 3a7 7 0 0 1-12-5" />
            ) : label === 'Start' ? (
              <path d="m9 5 11 7-11 7Z" />
            ) : (
              <rect x="6" y="6" width="12" height="12" rx="2" />
            )}
          </svg>
        </span>
        {busy && id === 'stop' ? busy : label}
      </button>
      <span className="header-command-error" role="status" hidden={!message}>
        {message}
      </span>
    </>
  );
}
function renderCommands() {
  for (const [id, label, run] of [
    [
      'collect',
      'Refresh Sources',
      async () => {
        await readerApi.collect();
        await reading.refresh();
      },
    ],
    ['stop', powerEnabled ? 'Stop' : 'Start', () => reading.setPower(!powerEnabled)],
  ] as const) {
    let host = commandHosts.get(id);
    if (!host) {
      const control = byId(id);
      host = document.createElement('span');
      host.className = 'header-command';
      control.replaceWith(host);
      commandHosts.set(id, host);
    }
    mountSurface(
      host,
      <Command id={id} label={label} run={run} disabled={id === 'stop' ? !powerAvailable : !commandsAvailable} />,
    );
  }
}
renderCommands();
document.querySelector('.reader-toolbar-scroll')!.addEventListener('focusin', (event) => {
  const control = event.target instanceof Element ? event.target.closest('button') : null;
  control?.scrollIntoView({block: 'nearest', inline: 'nearest'});
});
admin.bindProblems(
  () => statusPanel.open(),
  () => {
    statusPanel.close();
    collectionPanel.close();
  },
);
reading.start();
