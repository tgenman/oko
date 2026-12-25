import {useLongPress} from './long-press';
import {useLayoutEffect, useEffect, useState, useRef} from 'react';
import type {NavigationEntry} from '../api/generated/types.gen';
import type {SourceState} from '../api/generated/types.gen';
export type Navigation = {
  folders: {id: string; title: string; count: number}[];
  feeds: (NavigationEntry & {folder_id: string})[];
  count: number;
};
import {mountSurface} from '../renderer';
import {createStore, useStore, saved, save, host} from './store';

export type Selection = {kind: 'all' | 'folder' | 'feed'; id: string | null; folder?: string | null};
export function SourceIcon({kind}: {kind: string}) {
  return (
    <span className={'source-icon ' + kind} aria-hidden="true">
      {kind === 'folder' ? (
        <svg viewBox="0 0 512 512" fill="currentColor">
          <path d="M496 152a56 56 0 0 0-56-56H220.11a23.9 23.9 0 0 1-13.31-4L179 73.41A55.77 55.77 0 0 0 147.89 64H72a56 56 0 0 0-56 56v48a8 8 0 0 0 8 8h464a8 8 0 0 0 8-8ZM16 392a56 56 0 0 0 56 56h368a56 56 0 0 0 56-56V216a8 8 0 0 0-8-8H24a8 8 0 0 0-8 8Z" />
        </svg>
      ) : kind === 'rss' ? (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4">
          <circle cx="5" cy="19" r="1.5" fill="currentColor" />
          <path d="M4 11a9 9 0 0 1 9 9M4 4a16 16 0 0 1 16 16" />
        </svg>
      ) : kind === 'youtube' ? (
        '▶'
      ) : kind === 'telegram' ? (
        '➤'
      ) : (
        '◷'
      )}
    </span>
  );
}
type MediaFetch = (path: string, signal?: AbortSignal) => Promise<Response>;
export function FeedAvatar({url, fetchMedia, kind}: {url: string; fetchMedia: MediaFetch; kind: string}) {
  const [image, setImage] = useState<string | null>(null),
    target = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    const controller = new AbortController();
    let active = true,
      started = false,
      objectUrl: string | null = null;
    setImage(null);
    const observer = new IntersectionObserver((entries) => {
      if (!active || started || !entries.some((entry) => entry.isIntersecting)) return;
      started = true;
      observer.disconnect();
      void (async () => {
        try {
          const response = await fetchMedia(url, controller.signal);
          if (!active || !response.ok) return;
          const blob = await response.blob();
          if (!active) return;
          objectUrl = URL.createObjectURL(blob);
          setImage(objectUrl);
        } catch {
          /* Optional source artwork falls back to the source icon. */
        }
      })();
    });
    if (target.current) observer.observe(target.current);
    return () => {
      active = false;
      observer.disconnect();
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [url, fetchMedia]);
  return (
    <span ref={target} style={{display: 'inline-flex', flex: 'none'}} aria-hidden="true">
      {image ? (
        <img className="source-avatar" src={image} alt="" onError={() => setImage(null)} />
      ) : (
        <SourceIcon kind={kind} />
      )}
    </span>
  );
}
function Title({
  title,
  kind,
  count,
  avatar,
  fetchMedia,
  completed = false,
}: {
  title: string;
  kind: string;
  count?: number;
  avatar?: string;
  fetchMedia?: MediaFetch;
  completed?: boolean;
}) {
  return (
    <>
      {avatar && fetchMedia ? (
        <FeedAvatar url={avatar} fetchMedia={fetchMedia} kind={kind} />
      ) : (
        <SourceIcon kind={kind} />
      )}
      <span className="tree-title">
        {title}
        {completed && <small className="feed-completed-label">All Read</small>}
      </span>
      {count !== undefined && <span className="tree-count">{count || ''}</span>}
    </>
  );
}
const byTitle = (a: {title: string; id: string}, b: {title: string; id: string}) =>
  a.title.localeCompare(b.title, undefined, {sensitivity: 'base'}) || a.id.localeCompare(b.id);
const feedIcon = (feed: Navigation['feeds'][number]) =>
  ['youtube', 'telegram'].includes(feed.kind) ? feed.kind : 'rss';
export function createReadingTree({
  onSelect,
  onFeedSettings,
  onFeedMenu,
  onFolderMenu,
  onWarning,
  onShowRead,
  fetchMedia,
}: {
  fetchMedia: MediaFetch;
  onSelect: (selection: Selection, reason: 'user' | 'reconcile') => void;
  onFolderMenu: (
    folder: Navigation['folders'][number],
    catalog: Navigation,
    x: number,
    y: number,
    trigger: HTMLElement,
  ) => void;
  onFeedMenu: (
    feed: Navigation['feeds'][number],
    folders: Navigation['folders'],
    x: number,
    y: number,
    trigger: HTMLElement,
  ) => void;
  onFeedSettings: (id: string, trigger: HTMLElement) => void;
  onWarning: () => void;
  onShowRead: () => void;
}) {
  let collapsed: Record<string, boolean> = {};
  try {
    const value: unknown = JSON.parse(saved('oko-reading-collapsed', '{}'));
    if (value && typeof value === 'object' && !Array.isArray(value)) collapsed = value as Record<string, boolean>;
  } catch {}
  const store = createStore({
    catalog: {folders: [], feeds: [], count: 0} as Navigation,
    sources: [] as SourceState[],
    selection: {kind: 'all', id: null} as Selection,
    collapsed,
    showRead: saved('oko-reading-show-read', 'false') === 'true',
    width: Number(saved('oko-reading-width', '280')) || 280,
  });
  function resize(value: number) {
    const state = store.get(),
      width = Math.max(220, Math.min(480, Math.max(220, window.innerWidth - 700), value));
    save('oko-reading-width', width);
    store.set({...state, width});
  }
  function select(selection: Selection) {
    store.set({...store.get(), selection});
    onSelect(selection, 'user');
  }
  function toggle(id: string) {
    const state = store.get(),
      collapsed = {...state.collapsed, [id]: !state.collapsed[id]};
    save('oko-reading-collapsed', JSON.stringify(collapsed));
    store.set({...state, collapsed});
  }
  function Tree() {
    const {catalog, sources, selection, collapsed, width, showRead} = useStore(store);
    const longPress = useLongPress();
    const completed = catalog.feeds.filter((feed) => !feed.has_unviewed).length;
    const visible = catalog.feeds
      .filter((feed) => showRead || feed.has_unviewed || (selection.kind === 'feed' && selection.id === feed.id))
      .sort(byTitle);
    const folders = catalog.folders
      .filter((folder) => showRead || catalog.feeds.some((feed) => feed.folder_id === folder.id && feed.has_unviewed))
      .sort(byTitle);
    const toggleRead = () => {
      save('oko-reading-show-read', String(!showRead));
      store.set({...store.get(), showRead: !showRead});
      onShowRead();
    };
    useLayoutEffect(() => {
      host('reading-nav').parentElement!.style.setProperty('--sidebar-width', width + 'px');
      host('sidebar-resize').setAttribute('aria-valuenow', String(width));
    }, [width]);
    useLayoutEffect(() => {
      const divider = host('sidebar-resize');
      const change = () => resize(store.get().width);
      const key = (event: KeyboardEvent) => {
        if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
          event.preventDefault();
          resize(store.get().width + (event.key === 'ArrowRight' ? 10 : -10));
        }
      };
      let moving = false;
      const down = (event: PointerEvent) => {
        if (event.button !== 0) return;
        moving = true;
        divider.setPointerCapture(event.pointerId);
      };
      const move = (event: PointerEvent) => {
        if (moving) resize(event.clientX);
      };
      const up = () => {
        moving = false;
      };
      window.addEventListener('resize', change);
      divider.addEventListener('keydown', key);
      divider.addEventListener('pointerdown', down);
      divider.addEventListener('pointermove', move);
      divider.addEventListener('pointerup', up);
      divider.addEventListener('pointercancel', up);
      return () => {
        window.removeEventListener('resize', change);
        divider.removeEventListener('keydown', key);
        divider.removeEventListener('pointerdown', down);
        divider.removeEventListener('pointermove', move);
        divider.removeEventListener('pointerup', up);
        divider.removeEventListener('pointercancel', up);
      };
    }, []);
    return (
      <>
        <div className="reading-tree-heading">
          <h2>Folders</h2>
          <button
            id="read-feeds-toggle"
            className={showRead ? 'showing-read' : ''}
            type="button"
            aria-pressed={showRead}
            onClick={toggleRead}
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" />
              <circle cx="12" cy="12" r="3" />
              {!showRead && <path d="m4 3 16 18" />}
            </svg>
            <span>{showRead ? 'Hide Read' : 'Show Read'}</span>
            <span className="read-feeds-count">{completed}</span>
          </button>
        </div>
        <button
          id="all-folders"
          className={selection.kind === 'all' ? 'active' : ''}
          aria-pressed={selection.kind === 'all'}
          onClick={() => select({kind: 'all', id: null})}
        >
          <Title title="All Items" kind="all" count={catalog.count} />
        </button>
        <div id="folders">
          {folders.map((folder) => (
            <div className="reading-group" key={folder.id}>
              <div className="tree-row folder-row">
                <button
                  type="button"
                  title={folder.title}
                  aria-label={folder.title}
                  className={
                    'tree-select ' + (selection.kind === 'folder' && selection.id === folder.id ? 'active' : '')
                  }
                  data-folder={folder.id}
                  data-tree-key={'folder/' + folder.id}
                  aria-pressed={selection.kind === 'folder' && selection.id === folder.id}
                  {...longPress((x, y, trigger) => onFolderMenu(folder, catalog, x, y, trigger))}
                  onKeyDown={(event) => {
                    if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
                      event.preventDefault();
                      const rect = event.currentTarget.getBoundingClientRect();
                      onFolderMenu(folder, catalog, rect.left, rect.bottom, event.currentTarget);
                    }
                  }}
                  onClick={() => select({kind: 'folder', id: folder.id})}
                >
                  <Title title={folder.title} kind="folder" count={folder.count} />
                </button>
                <button
                  type="button"
                  className="tree-collapse"
                  title={(collapsed[folder.id] ? 'Expand ' : 'Collapse ') + folder.title}
                  aria-label={(collapsed[folder.id] ? 'Expand ' : 'Collapse ') + folder.title}
                  data-collapse={folder.id}
                  data-tree-key={'collapse/' + folder.id}
                  aria-expanded={!collapsed[folder.id]}
                  aria-controls={'reading-folder-' + folder.id}
                  onClick={() => toggle(folder.id)}
                >
                  <span className="tree-chevron" aria-hidden="true">
                    <svg viewBox="0 0 20 20">
                      <path d="m7 4 6 6-6 6" />
                    </svg>
                  </span>
                </button>
              </div>
              <div id={'reading-folder-' + folder.id} hidden={!!collapsed[folder.id]}>
                {visible
                  .filter((feed) => feed.folder_id === folder.id)
                  .map((feed) => {
                    const source = sources.find((item) => item.feed_id === feed.id),
                      warning = [source?.message, source?.gap]
                        .filter((text): text is string => Boolean(text))
                        .join(' · ');
                    return (
                      <div className="tree-row feed-row" key={feed.id}>
                        <button
                          type="button"
                          className={
                            'tree-select ' +
                            (!feed.has_unviewed ? 'feed-completed ' : '') +
                            (selection.kind === 'feed' && selection.id === feed.id ? 'active' : '')
                          }
                          title={feed.title}
                          aria-label={feed.title}
                          data-feed={feed.id}
                          data-tree-key={'feed/' + feed.id}
                          aria-pressed={selection.kind === 'feed' && selection.id === feed.id}
                          onClick={() => select({kind: 'feed', id: feed.id, folder: folder.id})}
                          {...longPress((x, y, trigger) =>
                            onFeedMenu(feed, [...catalog.folders].sort(byTitle), x, y, trigger),
                          )}
                          onKeyDown={(event) => {
                            if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
                              event.preventDefault();
                              const rect = event.currentTarget.getBoundingClientRect();
                              onFeedMenu(
                                feed,
                                [...catalog.folders].sort(byTitle),
                                rect.left,
                                rect.bottom,
                                event.currentTarget,
                              );
                            }
                          }}
                          onDoubleClick={(event) => onFeedSettings(feed.id, event.currentTarget)}
                        >
                          <Title
                            title={feed.title}
                            kind={feedIcon(feed)}
                            count={feed.count}
                            completed={!feed.has_unviewed}
                            avatar={feed.avatar_url ?? undefined}
                            fetchMedia={fetchMedia}
                          />
                        </button>
                        {warning && (
                          <button
                            type="button"
                            title={warning}
                            aria-label={warning}
                            className="tree-warning"
                            data-tree-key={'warning/' + feed.id}
                            onClick={onWarning}
                          >
                            ⚠
                          </button>
                        )}
                      </div>
                    );
                  })}
              </div>
            </div>
          ))}
        </div>
      </>
    );
  }
  mountSurface(host('reading-nav'), <Tree />);
  resize(store.get().width);
  return {
    get selection() {
      return store.get().selection;
    },
    get showRead() {
      return store.get().showRead;
    },
    update(catalog: Navigation, sources: SourceState[] = []) {
      const state = store.get();
      let selection = state.selection,
        changed = false,
        moved = false,
        collapsed = state.collapsed;
      if (selection.kind === 'feed') {
        const feed = catalog.feeds.find((feed) => feed.id === selection.id);
        if (!feed) {
          selection = catalog.folders.some((folder) => folder.id === selection.folder)
            ? {kind: 'folder', id: selection.folder!}
            : {kind: 'all', id: null};
          changed = true;
        } else if (feed.folder_id !== selection.folder) {
          selection = {...selection, folder: feed.folder_id};
          collapsed = {...collapsed, [feed.folder_id]: false};
          save('oko-reading-collapsed', JSON.stringify(collapsed));
          moved = true;
        }
      } else if (selection.kind === 'folder' && !catalog.folders.some((folder) => folder.id === selection.id)) {
        selection = {kind: 'all', id: null};
        changed = true;
      }
      const focus = (document.activeElement as HTMLElement | null)?.dataset.treeKey,
        scroll = host('reading-nav').scrollTop;
      store.set({...state, catalog, sources, selection, collapsed});
      host('reading-nav').scrollTop = scroll;
      if (focus)
        [...host('reading-nav').querySelectorAll<HTMLElement>('[data-tree-key]')]
          .find((node) => node.dataset.treeKey === focus)
          ?.focus({preventScroll: true});
      if (moved)
        [...host('folders').querySelectorAll<HTMLElement>('[data-feed]')]
          .find((node) => node.dataset.feed === selection.id)
          ?.scrollIntoView({block: 'nearest'});
      if (changed) onSelect(selection, 'reconcile');
      return changed;
    },
    clear() {
      store.set({...store.get(), catalog: {folders: [], feeds: [], count: 0}, sources: []});
    },
  };
}
