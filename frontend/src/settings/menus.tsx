import {mountSurface} from '../renderer';
import type {ReaderApi} from '../api/reader';
import type {RuntimeStatus, SourceState, RecoveryIntent, AffectedResource} from '../api/generated/types.gen';
import {Models} from './models';
import {YouTubeSettings, YouTubeSummary} from './youtube';
import {MenusOwner, type DialogName, type Discard} from './owner';
import {Editor, useOwner} from './editor';
import {RSS} from './connections';
import {Telegram} from './telegram';
function Header({owner, name, title}: {owner: MenusOwner; name: DialogName; title: string}) {
  useOwner(owner);
  return (
    <>
      {name !== 'add' && (
        <button className="settings-back" hidden={!owner.stack.length} onClick={() => owner.back()}>
          ‹ Back
        </button>
      )}
      <h1 id={name + '-heading'}>{title}</h1>
      <button
        id={name + '-close'}
        onClick={() => {
          owner.close(name);
          (document.getElementById(name + '-dialog') as HTMLDialogElement).close();
        }}
      >
        Close
      </button>
    </>
  );
}
function ActiveEditor({owner, name}: {owner: MenusOwner; name: DialogName}) {
  useOwner(owner);
  return owner.active === name ? (
    <>
      <Editor owner={owner} />
      <p id="settings-message" role="status">
        {owner.settingsMessage}
      </p>
    </>
  ) : null;
}
function Tree({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  return (
    <>
      {[...owner.subscriptions.folders]
        .sort((a, b) => a.title.localeCompare(b.title, undefined, {sensitivity: 'base'}) || a.id.localeCompare(b.id))
        .map((folder) => (
          <div key={folder.id} className="feed-group">
            <div className="tree-row folder-row">
              <button
                type="button"
                className="tree-select"
                title={folder.title}
                aria-label={folder.title}
                data-owner={'folder/' + folder.id}
                data-tree-key={'folder/' + folder.id}
                aria-pressed={owner.selected === 'folder/' + folder.id}
                onClick={() => void owner.select('folder/' + folder.id)}
              >
                <span className="source-icon folder" aria-hidden="true">
                  <svg viewBox="0 0 512 512" fill="currentColor">
                    <path d="M496 152a56 56 0 0 0-56-56H220.11a23.9 23.9 0 0 1-13.31-4L179 73.41A55.77 55.77 0 0 0 147.89 64H72a56 56 0 0 0-56 56v48a8 8 0 0 0 8 8h464a8 8 0 0 0 8-8ZM16 392a56 56 0 0 0 56 56h368a56 56 0 0 0 56-56V216a8 8 0 0 0-8-8H24a8 8 0 0 0-8 8Z" />
                  </svg>
                </span>
                <span className="tree-title">{folder.title}</span>
              </button>
              <button
                type="button"
                className="tree-collapse"
                aria-label={(owner.collapsed.has(folder.id) ? 'Expand ' : 'Collapse ') + folder.title}
                data-tree-key={'collapse/' + folder.id}
                aria-expanded={!owner.collapsed.has(folder.id)}
                aria-controls={'settings-folder-' + folder.id}
                onClick={() => {
                  if (owner.collapsed.has(folder.id)) owner.collapsed.delete(folder.id);
                  else owner.collapsed.add(folder.id);
                  owner.changed();
                }}
              >
                <span className="tree-chevron" aria-hidden="true">
                  <svg viewBox="0 0 20 20">
                    <path d="m7 4 6 6-6 6" />
                  </svg>
                </span>
              </button>
            </div>
            <div id={'settings-folder-' + folder.id} hidden={owner.collapsed.has(folder.id)}>
              {owner.subscriptions.feeds
                .filter((feed) => feed.folder_id === folder.id)
                .sort(
                  (a, b) =>
                    a.title.localeCompare(b.title, undefined, {sensitivity: 'base'}) || a.id.localeCompare(b.id),
                )
                .map((feed) => (
                  <div key={feed.id} className="tree-row feed-row">
                    <button
                      type="button"
                      className="tree-select feed-child"
                      title={feed.title}
                      aria-label={feed.title}
                      data-owner={'feed/' + feed.id}
                      data-tree-key={'feed/' + feed.id}
                      aria-pressed={owner.selected === 'feed/' + feed.id}
                      onClick={() => void owner.select('feed/' + feed.id)}
                    >
                      <span
                        className={'source-icon ' + (['telegram', 'youtube'].includes(feed.kind) ? feed.kind : 'rss')}
                        aria-hidden="true"
                      >
                        {feed.kind === 'youtube' ? (
                          '▶'
                        ) : feed.kind === 'telegram' ? (
                          '➤'
                        ) : (
                          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4">
                            <circle cx="5" cy="19" r="1.5" fill="currentColor" />
                            <path d="M4 11a9 9 0 0 1 9 9M4 4a16 16 0 0 1 16 16" />
                          </svg>
                        )}
                      </span>
                      <span className="tree-title">{feed.title}</span>
                      <span className="tree-chevron" aria-hidden="true">
                        <svg viewBox="0 0 20 20">
                          <path d="m7 4 6 6-6 6" />
                        </svg>
                      </span>
                    </button>
                  </div>
                ))}
            </div>
          </div>
        ))}
      {!owner.subscriptions.folders.length && <p>No feeds yet. Add a source.</p>}
    </>
  );
}
function FeedLayout({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  return (
    <div id="feeds-layout">
      <div id="feed-list">
        <div id="feed-tree">
          <Tree owner={owner} />
        </div>
      </div>
      <div id="feed-detail" hidden={!owner.selected}>
        <h2 id="owner-heading" hidden={owner.currentPath?.startsWith('feed/') && owner.page === 'home'}>
          {owner.currentPath ? owner.describe(owner.currentPath.split('/')[0]!, owner.currentPath.split('/')[1]!) : ''}
        </h2>
        <div id="object-settings">
          <ActiveEditor owner={owner} name="feeds" />
        </div>
      </div>
    </div>
  );
}
function Add({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  return (
    <>
      <div className="dialog-header">
        <Header owner={owner} name="add" title="Add Feed" />
      </div>
      <div role="tablist" aria-label="Source Type">
        {[
          ['rss', 'RSS / YouTube'],
          ['telegram', 'Telegram'],
        ].map(([name, title]) => (
          <button
            key={name}
            id={'add-' + name + '-tab'}
            role="tab"
            aria-selected={owner.tab === name}
            aria-controls={name + '-connection'}
            onClick={() => {
              owner.menuOperations.invalidate();
              owner.tab = name!;
              owner.changed();
              for (const callback of owner.onTabChange) callback(name!);
            }}
          >
            {title}
          </button>
        ))}
      </div>
      <fieldset disabled={!owner.workAllowed} style={{border: 0, padding: 0, margin: 0}}>
        <RSS owner={owner} />
        <Telegram owner={owner} />
      </fieldset>
      <p id="add-message" role="status">
        {owner.addMessage}
      </p>
    </>
  );
}
export function createMenus({
  readerApi,
  api,
  onChanged,
  fetchMedia,
}: {
  readerApi: ReaderApi;
  fetchMedia?: (path: string, signal?: AbortSignal) => Promise<Response>;
  api: {discardDraft: Discard};
  onChanged: () => void;
}) {
  const owner = new MenusOwner(readerApi, onChanged, api.discardDraft, fetchMedia);
  document.getElementById('settings-editor')?.remove();
  mountSurface(document.getElementById('global-settings')!, <ActiveEditor owner={owner} name="settings" />);
  for (const name of ['settings', 'feeds'] as const)
    mountSurface(
      document.getElementById(name + '-dialog')!.querySelector('.dialog-header') as HTMLElement,
      <Header owner={owner} name={name} title={name === 'settings' ? 'Oko Settings' : 'Feeds and Folders'} />,
    );
  const feeds = document.getElementById('feeds-layout')!;
  const host = document.createElement('div');
  feeds.replaceWith(host);
  mountSurface(host, <FeedLayout owner={owner} />);
  mountSurface(document.getElementById('add-dialog')!, <Add owner={owner} />);
  for (const page of document.querySelectorAll('#settings-dialog > [data-settings-page]'))
    if (['models', 'llamacpp', 'codex'].includes((page as HTMLElement).dataset.settingsPage || '')) page.remove();
  const modelsHost = document.createElement('div');
  document.getElementById('settings-dialog')!.append(modelsHost);
  mountSurface(modelsHost, <Models owner={owner} />);
  mountSurface(document.getElementById('youtube-short-status')!, <YouTubeSummary owner={owner} />);
  const oldYoutube = document.querySelector<HTMLElement>('#settings-dialog > [data-settings-page="youtube"]')!;
  const youtubeHost = document.createElement('div');
  oldYoutube.replaceWith(youtubeHost);
  mountSurface(youtubeHost, <YouTubeSettings owner={owner} />);
  const settingsPages = [...document.getElementById('settings-dialog')!.children].filter(
    (node) => node instanceof HTMLElement && node.dataset.settingsPage,
  ) as HTMLElement[];
  const sync = () => {
    for (const page of settingsPages)
      page.hidden = owner.active !== 'settings' || page.dataset.settingsPage !== owner.page;
    for (const name of ['settings', 'feeds'])
      document.getElementById(name + '-dialog')!.dataset.settingsView = owner.page;
  };
  owner.subscribe(sync);
  for (const button of document.querySelectorAll<HTMLButtonElement>('[data-settings-target]'))
    if (!button.closest('#settings-editor'))
      button.onclick = () => owner.navigate(button.dataset.settingsTarget!, button);
  for (const name of ['add', 'feeds', 'settings'] as const) {
    document.getElementById(name + '-open')!.onclick = (event) =>
      void owner.open(name, event.currentTarget as HTMLElement);
    const dialog = document.getElementById(name + '-dialog') as HTMLDialogElement;
    dialog.addEventListener('cancel', () => owner.close(name));
    dialog.addEventListener('close', () => {
      if (!dialog.open) owner.close(name);
    });
  }
  return {
    isOpen: () => owner.active !== null,
    openFolder: (id: string, trigger?: HTMLElement) => owner.open('feeds', trigger, 'folder/' + id),
    folderChanged: (id: string, removed = false) => owner.folderChanged(id, removed),
    removeFeed: (id: string) => owner.removeFeed({id}, true),
    async feedMoved(id: string) {
      owner.invalidateStatus();
      owner.needsRefresh.add('feed/' + id);
      await owner.refresh();
      if (owner.currentPath === 'feed/' + id) await owner.loadSettings();
    },
    statusRevision: () => owner.statusRevision,
    status: (state: RuntimeStatus, revision?: number) => owner.status(state, revision),
    workAllowed: (allowed: boolean) => owner.setWorkAllowed(allowed),
    sources: (sources: SourceState[]) => {
      owner.sources = sources;
      owner.changed();
    },
    openFeed: (id: string, trigger?: HTMLElement) => owner.open('feeds', trigger, 'feed/' + id),
    async openStatus(target: RecoveryIntent | AffectedResource, trigger?: HTMLElement) {
      if (target.kind === 'connect_source') {
        const intent = await owner.open('add', trigger);
        if (!intent?.current) return;
        owner.tab = target.source_kind === 'telegram' ? 'telegram' : 'rss';
        owner.changed();
        for (const callback of owner.onTabChange) callback(owner.tab);
        return;
      }
      let path: string | undefined,
        page = 'home';
      if (target.kind === 'feed') {
        path = 'feed/' + target.feed_id;
        page = 'feed-connection';
      } else if (target.kind === 'folder') path = 'folder/' + target.folder_id;
      else if (target.kind === 'change_setting' || target.kind === 'settings') {
        const settings = target.target;
        if (settings.scope !== 'oko') path = settings.scope + '/' + settings.owner;
        if (target.kind === 'change_setting' && target.keys.length === 1) page = 'field/' + target.keys[0];
      } else if (target.kind === 'configure_processor' || target.kind === 'processor') page = target.processor_id;
      else return;
      const intent = await owner.open(path ? 'feeds' : 'settings', trigger, path);
      if (!intent?.current) return;
      owner.navigate(page, trigger);
    },
    stop() {
      owner.stop();
    },
  };
}
