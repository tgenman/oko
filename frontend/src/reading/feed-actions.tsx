import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import {createPortal} from 'react-dom';
import {feedPatch} from '../api/generated/sdk.gen';
import type {RemoveFeedResult} from '../api/generated/types.gen';
import {ReaderError, type ReaderApi} from '../api/reader';
import {mountSurface} from '../renderer';
import {reportError} from '../status/debug';
import {createStore, useStore, errorMessage} from './store';
import type {Navigation} from './tree';
import {createCompletion} from './completion';
type Feed = Navigation['feeds'][number];
type Target = {feed: Feed; folders: Navigation['folders']; x: number; y: number; trigger: HTMLElement};
type State = {
  target: Target | null;
  dialog: 'read' | 'delete' | 'new_folder' | null;
  busy: boolean;
  message: string;
  name: string;
  uncertain: boolean;
  generation: number;
};
export function createFeedActions({
  readerApi,
  isStopped,
  canRefresh,
  onRefresh,
  onSettings,
  onChanged,
  onSettled,
  onMove,
  removeFeed,
}: {
  readerApi: ReaderApi;
  isStopped: () => boolean;
  canRefresh: () => boolean;
  onRefresh: (id: string) => Promise<void>;
  onSettings: (id: string, trigger: HTMLElement) => void;
  onChanged: () => void;
  onSettled: (feed: string) => void;
  onMove: (feed: string) => Promise<void>;
  removeFeed: (id: string) => Promise<RemoveFeedResult | undefined>;
}) {
  const store = createStore<State>({
    target: null,
    dialog: null,
    busy: false,
    message: '',
    name: '',
    uncertain: false,
    generation: 0,
  });
  const completion = createCompletion({
    readerApi,
    isStopped,
    onSettled: (target) => onSettled(target.id),
    onConfirmed: () => close(),
  });
  const pending = new Set<string>();
  let catalog: Navigation = {folders: [], feeds: [], count: 0};
  const current = (state: State) =>
    !isStopped() &&
    store.get().generation === state.generation &&
    store.get().target?.feed.id === state.target?.feed.id;
  function close(focus = true) {
    completion.close();
    const state = store.get();
    store.set({...state, target: null, dialog: null, message: '', busy: false, generation: state.generation + 1});
    if (focus && state.target?.trigger.isConnected) state.target.trigger.focus({preventScroll: true});
  }
  function prepareRead() {
    const state = store.get();
    if (!state.target || isStopped() || pending.has(state.target.feed.id)) return;
    store.set({...state, dialog: 'read', message: ''});
    void completion.open({scope: 'feed', id: state.target.feed.id});
  }
  async function mutate(action: 'delete' | 'move' | 'new_folder', folder?: string) {
    const state = store.get(),
      target = state.target;
    if (!target || state.busy || isStopped() || state.uncertain) return;
    const id = target.feed.id;
    if (pending.has(id) || completion.pending({scope: 'feed', id})) return;
    const title = state.name.trim();
    if (action === 'new_folder') {
      if (!title) {
        store.set({...state, message: 'Enter a folder name.'});
        return;
      }
      if (target.folders.some((f) => f.title === title)) {
        store.set({...state, message: 'A folder with this name already exists.'});
        return;
      }
    }
    pending.add(id);
    store.set({...state, busy: true, message: ''});
    try {
      if (action === 'delete') {
        const result = await removeFeed(id);
        if (!result) throw new Error('Deletion failed');
      } else if (action === 'new_folder') {
        await readerApi.command({operation: 'feed_patch', feed_id: id, fields: ['new_folder']}, (headers) =>
          feedPatch({client: readerApi.client, headers, path: {identity: id}, body: {new_folder: title}}),
        );
        await onMove(id);
      } else {
        await readerApi.command({operation: 'feed_patch', feed_id: id, fields: ['folder_id']}, (headers) =>
          feedPatch({client: readerApi.client, headers, path: {identity: id}, body: {folder_id: folder!}}),
        );
        await onMove(id);
      }
      if (current(state)) close();
    } catch (error) {
      reportError(error, 'Feed action');
      if (current(state)) {
        const uncertain = action === 'new_folder' && (!(error instanceof ReaderError) || !error.confirmed);
        store.set({
          ...store.get(),
          busy: false,
          uncertain,
          message: uncertain ? 'Action outcome unknown. Check Status before trying again.' : errorMessage(error),
        });
      }
    } finally {
      pending.delete(id);
      if (store.get().target?.feed.id === id) store.set({...store.get(), busy: false});
      onChanged();
    }
  }
  function FolderMenu({target, busy}: {target: Target; busy: boolean}) {
    const [open, setOpen] = useState(false),
      [left, setLeft] = useState(false),
      [top, setTop] = useState(0);
    const ref = useRef<HTMLDivElement>(null);
    function expand() {
      if (busy) return;
      const box = ref.current!.getBoundingClientRect();
      setLeft(box.right + 232 > innerWidth - 8);
      setTop(Math.min(0, innerHeight - 8 - box.top - Math.min(320, target.folders.length * 38 + 59)));
      setOpen(true);
    }
    return (
      <div
        className="feed-folder-action"
        ref={ref}
        onMouseEnter={expand}
        onMouseLeave={() => setOpen(false)}
        onKeyDown={(event) => {
          if (event.key === 'ArrowRight') {
            event.preventDefault();
            event.stopPropagation();
            expand();
            queueMicrotask(() =>
              ref.current
                ?.querySelector<HTMLButtonElement>('[role=menuitemradio]:not(:disabled),[data-new-folder]')
                ?.focus(),
            );
          }
          if ((event.key === 'ArrowLeft' || event.key === 'Escape') && open) {
            event.preventDefault();
            event.stopPropagation();
            setOpen(false);
            ref.current?.querySelector<HTMLButtonElement>('button')?.focus();
          }
        }}
      >
        <button
          role="menuitem"
          disabled={busy}
          aria-haspopup="menu"
          aria-expanded={open}
          onClick={() => (open ? setOpen(false) : expand())}
        >
          <span aria-hidden="true">▱</span>Move to Folder
          <span className="feed-submenu-arrow" aria-hidden="true">
            ›
          </span>
        </button>
        {open && (
          <div
            role="menu"
            aria-label="Move to Folder"
            className={'feed-folder-menu ' + (left ? 'left' : '')}
            style={{top}}
          >
            {target.folders.map((folder) => (
              <button
                role="menuitemradio"
                aria-checked={folder.id === target.feed.folder_id}
                key={folder.id}
                disabled={busy || folder.id === target.feed.folder_id}
                onClick={() => void mutate('move', folder.id)}
              >
                <span className="feed-folder-check" aria-hidden="true">
                  {folder.id === target.feed.folder_id ? '✓' : ''}
                </span>
                {folder.title}
              </button>
            ))}
            <hr />
            <button
              role="menuitem"
              data-new-folder
              disabled={busy}
              onClick={() => store.set({...store.get(), dialog: 'new_folder', name: '', message: '', uncertain: false})}
            >
              <span className="feed-folder-check" aria-hidden="true">
                ＋
              </span>
              New Folder…
            </button>
          </div>
        )}
      </div>
    );
  }
  function Surface() {
    const state = useStore(store),
      confirmation = useStore(completion),
      {target, dialog} = state,
      busy = state.busy || (dialog === 'read' && confirmation.busy);
    const ref = useRef<HTMLDivElement>(null),
      modal = useRef<HTMLDialogElement>(null),
      name = useRef<HTMLInputElement>(null);
    useLayoutEffect(() => {
      if (target && !dialog) ref.current?.querySelector<HTMLButtonElement>('[role=menuitem]:not(:disabled)')?.focus();
    }, [target?.feed.id, state.generation, dialog]);
    useLayoutEffect(() => {
      const node = modal.current;
      if (dialog && node && !node.open) {
        node.showModal();
        if (dialog === 'new_folder') name.current?.focus();
      }
    }, [dialog, state.generation]);
    useEffect(() => {
      if (!target || dialog) return;
      const pointer = (event: PointerEvent) => {
        if (!ref.current?.contains(event.target as Node)) close(false);
      };
      const scroll = (event: Event) => {
        if (!ref.current?.contains(event.target as Node)) close(false);
      };
      window.addEventListener('pointerdown', pointer);
      window.addEventListener('resize', closeMenu);
      window.addEventListener('scroll', scroll, true);
      function closeMenu() {
        close(false);
      }
      return () => {
        window.removeEventListener('pointerdown', pointer);
        window.removeEventListener('resize', closeMenu);
        window.removeEventListener('scroll', scroll, true);
      };
    }, [target?.feed.id, dialog]);
    if (!target) return null;
    const disabled =
      busy ||
      isStopped() ||
      pending.has(target.feed.id) ||
      completion.pending({scope: 'feed', id: target.feed.id}) ||
      target.feed.connection === 'deleting';
    function keys(event: React.KeyboardEvent) {
      const node = event.target as HTMLElement;
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
        return;
      }
      if (event.key === 'Tab') {
        close(false);
        return;
      }
      if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
        event.preventDefault();
        const owner = node.closest('[role=menu]');
        const options = [
          ...owner!.querySelectorAll<HTMLButtonElement>(
            ':scope > button:not(:disabled), :scope > .feed-folder-action > button:not(:disabled)',
          ),
        ];
        const index = options.indexOf(node as HTMLButtonElement),
          next =
            event.key === 'Home'
              ? 0
              : event.key === 'End'
                ? options.length - 1
                : (index + (event.key === 'ArrowDown' ? 1 : options.length - 1)) % options.length;
        options[next]?.focus();
      }
    }
    if (dialog === 'new_folder')
      return createPortal(
        <dialog
          id="feed-action-dialog"
          className="feed-create-folder-dialog"
          ref={modal}
          aria-labelledby="feed-action-heading"
          onCancel={(event) => {
            event.preventDefault();
            close();
          }}
        >
          <form
            onSubmit={(event) => {
              event.preventDefault();
              void mutate('new_folder');
            }}
          >
            <h2 id="feed-action-heading">New Folder</h2>
            <label htmlFor="feed-new-folder-name">Folder name</label>
            <input
              ref={name}
              id="feed-new-folder-name"
              maxLength={200}
              value={state.name}
              disabled={disabled || state.uncertain}
              aria-describedby="feed-new-folder-help feed-new-folder-message"
              aria-invalid={!!state.message}
              placeholder="e.g. Science"
              onChange={(event) => store.set({...store.get(), name: event.target.value, message: ''})}
            />
            <p id="feed-new-folder-help">Move “{target.feed.title}” to this folder.</p>
            <p role="status" id="feed-new-folder-message">
              {state.message}
            </p>
            <div className="feed-dialog-actions">
              <button type="button" id="feed-action-cancel" onClick={() => close()}>
                Cancel
              </button>
              <button
                type="submit"
                id="feed-action-confirm"
                className="feed-create-folder-confirm"
                disabled={disabled || state.uncertain}
              >
                Create &amp; Move
              </button>
            </div>
          </form>
        </dialog>,
        document.body,
      );
    return createPortal(
      <>
        {!dialog ? (
          <div
            ref={ref}
            id="feed-context-menu"
            role="menu"
            aria-label={target.feed.title}
            className="feed-context-menu"
            style={{
              left: Math.max(8, Math.min(target.x, innerWidth - 260)),
              top: Math.max(8, Math.min(target.y, innerHeight - 295)),
            }}
            onKeyDown={keys}
          >
            <button
              role="menuitem"
              disabled={disabled || !canRefresh()}
              onClick={() => {
                const id = target.feed.id;
                close();
                void onRefresh(id);
              }}
            >
              <span aria-hidden="true">↻</span>Refresh
            </button>
            <button role="menuitem" disabled={disabled || !target.feed.has_unviewed} onClick={() => void prepareRead()}>
              <span aria-hidden="true">✓</span>Mark All as Read
            </button>
            <button
              role="menuitem"
              disabled={disabled}
              onClick={() => {
                close(false);
                onSettings(target.feed.id, target.trigger);
              }}
            >
              <span aria-hidden="true">⚙</span>Settings…
            </button>
            <FolderMenu key={state.generation} target={target} busy={disabled} />
            <hr />
            <button
              role="menuitem"
              className="danger"
              disabled={disabled}
              onClick={() => store.set({...state, dialog: 'delete', message: ''})}
            >
              <span aria-hidden="true">⌫</span>Delete…
            </button>
            {state.message && <p role="status">{state.message}</p>}
          </div>
        ) : (
          <dialog
            id="feed-action-dialog"
            ref={modal}
            aria-labelledby="feed-action-heading"
            onCancel={(event) => {
              event.preventDefault();
              close();
            }}
            onClose={() => {
              if (store.get().dialog) close();
            }}
          >
            <h2 id="feed-action-heading">
              {dialog === 'read' ? 'Mark All as Read' : 'Delete Feed'} · {target.feed.title}
            </h2>
            {dialog === 'read' ? (
              <>
                <p id="feed-completion-count">
                  {confirmation.preview
                    ? `Items: ${confirmation.preview.publications_count}, including hidden and unloaded items.`
                    : confirmation.loading
                      ? 'Counting…'
                      : 'No current confirmation'}
                </p>
                <p>
                  Collected text, versions, media and processing results for this feed will be deleted. The feed stays
                  connected. Messages in Telegram are not marked as read.
                </p>
              </>
            ) : (
              <>
                <p>
                  The feed, collected items, versions, media, processing results and settings will be deleted from Oko.
                </p>
                <p>
                  {target.feed.kind === 'telegram'
                    ? 'The web subscription will be completely removed from Oko. It does not use a Telegram account.'
                    : 'The original source will remain available. Adding it again will start a new collection.'}
                </p>
              </>
            )}
            <div className="feed-dialog-actions">
              <button id="feed-action-cancel" onClick={() => close()}>
                Cancel
              </button>
              <button
                id="feed-action-confirm"
                className={dialog === 'delete' ? 'danger' : ''}
                disabled={disabled || (dialog === 'read' && !confirmation.canConfirm)}
                onClick={() => (dialog === 'read' ? void completion.confirm() : void mutate('delete'))}
              >
                {dialog === 'read' ? 'Mark All as Read' : 'Delete Feed'}
              </button>
            </div>
            <p role="status">{dialog === 'read' ? confirmation.message : state.message}</p>
          </dialog>
        )}
      </>,
      document.body,
    );
  }
  const host = document.createElement('div');
  document.body.append(host);
  mountSurface(host, <Surface />);
  return {
    close,
    open(feed: Feed, folders: Navigation['folders'], x: number, y: number, trigger: HTMLElement) {
      if (isStopped()) return;
      completion.close();
      store.set({
        target: {feed, folders, x, y, trigger},
        dialog: null,
        message: '',
        name: '',
        uncertain: false,
        busy: pending.has(feed.id),
        generation: store.get().generation + 1,
      });
    },
    update(next: Navigation) {
      catalog = next;
      const state = store.get();
      if (!state.target) return;
      const feed = catalog.feeds.find((f) => f.id === state.target!.feed.id);
      if (!feed) {
        close(false);
        return;
      }
      store.set({
        ...state,
        target: {
          ...state.target,
          feed,
          folders: [...catalog.folders].sort(
            (a, b) => a.title.localeCompare(b.title, undefined, {sensitivity: 'base'}) || a.id.localeCompare(b.id),
          ),
        },
      });
    },
    stop() {
      close(false);
    },
  };
}
