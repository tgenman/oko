import {newsTitle} from './title';
import {copyText} from '../browser-platform';
import {useEffect, useLayoutEffect, useRef} from 'react';
import {createPortal} from 'react-dom';
import {readCards, unreadCards, rebuildPublication} from '../api/generated/sdk.gen';
import type {CardView as ReadingCard} from './resources';
import {type ReaderApi} from '../api/reader';
import {mountSurface} from '../renderer';
import {reportError} from '../status/debug';
import {createStore, useStore, errorMessage} from './store';
export type NewsContext = {key: string; cards: ReadingCard[]};
type Direction = 'above' | 'below' | 'one';
const labels = {above: 'Mark Above as Read', below: 'Mark Below as Read', one: 'Mark as Read'};
type Target = {card: ReadingCard; context: NewsContext; trigger: HTMLElement; x: number; y: number};
type State = {
  target: Target | null;
  confirmation: ReadingCard[] | null;
  direction: Direction;
  busy: boolean;
  done: number;
  message: string;
  notice: string;
  generation: number;
};
export function createNewsActions({
  readerApi,
  isStopped,
  onViewed,
  onRefresh,
  onPreview,
}: {
  readerApi: ReaderApi;
  isStopped: () => boolean;
  onViewed: (id: string) => void;
  onRefresh: () => void;
  onPreview: (ids: string[]) => void;
}) {
  const store = createStore<State>({
    target: null,
    confirmation: null,
    direction: 'one',
    busy: false,
    done: 0,
    message: '',
    notice: '',
    generation: 0,
  });
  const inFlight = new Set<string>();
  let run: {cancelled: boolean} | null = null;
  const current = (state: State) => !isStopped() && store.get().generation === state.generation;
  function close(focus = true) {
    if (run) run.cancelled = true;
    const state = store.get();
    if (!state.target) return;
    store.set({...state, target: null, confirmation: null, busy: false, message: '', generation: state.generation + 1});
    onPreview([]);
    if (focus && state.target?.trigger.isConnected) state.target.trigger.focus({preventScroll: true});
  }
  function range(target: Target, direction: Direction) {
    const rows = target.context.cards,
      index = rows.findIndex((c) => c.id === target.card.id);
    return index < 0
      ? []
      : direction === 'above'
        ? rows.slice(0, index)
        : direction === 'below'
          ? rows.slice(index + 1)
          : [target.card];
  }
  function choose(direction: Direction) {
    const state = store.get();
    if (!state.target || state.busy || isStopped()) return;
    const cards = range(state.target, direction);
    if (!cards.length) return;
    onPreview([]);
    if (direction === 'one') void mark(cards, direction);
    else store.set({...state, confirmation: cards, direction, done: 0, message: ''});
  }
  async function mark(cards: ReadingCard[], direction: Direction) {
    const state = store.get();
    if (state.busy || run || isStopped()) return;
    const operation = {cancelled: false};
    run = operation;
    store.set({...state, confirmation: cards, direction, busy: true, done: 0, message: ''});
    let done = 0;
    try {
      await readCards({client: readerApi.client, body: {ids: cards.map((card) => card.id)}});
      for (const card of cards) {
        done++;
        onViewed(card.id);
      }
      if (current(state)) {
        close();
        store.set({...store.get(), notice: `Marked as read: ${done}`});
      }
    } catch (error) {
      reportError(error, 'Mark news as read');
      if (current(state))
        store.set({
          ...store.get(),
          busy: false,
          message: `Could not confirm whether the items were marked. Retrying is safe. ${errorMessage(error)}`,
        });
    } finally {
      if (run === operation) run = null;
      store.set({...store.get()});
      onRefresh();
    }
  }
  async function reload() {
    const state = store.get(),
      target = state.target;
    if (!target || state.busy || isStopped() || inFlight.has(target.card.id)) return;
    inFlight.add(target.card.id);
    store.set({...state, busy: true, message: ''});
    try {
      await readerApi.command({operation: 'rebuild_publication', material_id: target.card.id}, (headers) =>
        rebuildPublication({client: readerApi.client, headers, path: {item: target.card.id}}),
      );
      if (current(state)) {
        close();
        store.set({...store.get(), notice: 'Publication reload queued'});
      }
    } catch (error) {
      reportError(error, 'Reload publication');
      if (current(state)) store.set({...store.get(), busy: false, message: errorMessage(error)});
    } finally {
      inFlight.delete(target.card.id);
      onRefresh();
    }
  }
  async function unread() {
    const state = store.get(),
      target = state.target;
    if (!target || state.busy || isStopped()) return;
    store.set({...state, busy: true, message: ''});
    try {
      await unreadCards({client: readerApi.client, body: {ids: [target.card.id]}});
      if (current(state)) {
        close();
        store.set({...store.get(), notice: 'Marked as unread'});
      }
    } catch (error) {
      reportError(error, 'Mark news as unread');
      if (current(state)) store.set({...store.get(), busy: false, message: errorMessage(error)});
    } finally {
      onRefresh();
    }
  }
  async function copy() {
    const state = store.get(),
      url = state.target?.card.source_url;
    if (!url) return;
    try {
      await copyText(url);
      if (current(state)) {
        close();
        store.set({...store.get(), notice: 'Link copied'});
      }
    } catch (error) {
      reportError(error, 'Copy link');
      if (current(state)) store.set({...store.get(), message: 'Could not copy link: ' + errorMessage(error)});
    }
  }
  function Surface() {
    const state = useStore(store),
      {target, confirmation} = state;
    const ref = useRef<HTMLDivElement>(null),
      dialog = useRef<HTMLDialogElement>(null);
    useLayoutEffect(() => {
      if (target && !confirmation)
        ref.current?.querySelector<HTMLElement>('[role=menuitem]:not(:disabled)')?.focus({preventScroll: true});
    }, [state.generation, !!confirmation]);
    useLayoutEffect(() => {
      if (confirmation && dialog.current && !dialog.current.open) dialog.current.showModal();
    }, [!!confirmation]);
    useEffect(() => {
      if (!target || confirmation) return;
      const pointer = (e: PointerEvent) => {
        if (!ref.current?.contains(e.target as Node)) close(false);
      };
      const scroll = (e: Event) => {
        if (!ref.current?.contains(e.target as Node)) close(false);
      };
      const resize = () => close(false);
      window.addEventListener('pointerdown', pointer);
      window.addEventListener('scroll', scroll, true);
      window.addEventListener('resize', resize);
      return () => {
        window.removeEventListener('pointerdown', pointer);
        window.removeEventListener('scroll', scroll, true);
        window.removeEventListener('resize', resize);
      };
    }, [state.generation, !!confirmation]);
    function keys(e: React.KeyboardEvent) {
      if (e.key === 'Escape') {
        e.preventDefault();
        close();
      } else if (e.key === 'Tab') close(false);
      else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) {
        e.preventDefault();
        const options = [...ref.current!.querySelectorAll<HTMLElement>('[role=menuitem]:not(:disabled)')],
          index = options.indexOf(document.activeElement as HTMLElement),
          next =
            e.key === 'Home'
              ? 0
              : e.key === 'End'
                ? options.length - 1
                : (index + (e.key === 'ArrowDown' ? 1 : options.length - 1)) % options.length;
        options[next]?.focus();
      }
    }
    return createPortal(
      <>
        {target && !confirmation && (
          <div
            id="news-context-menu"
            ref={ref}
            role="menu"
            aria-label={newsTitle(target.card.title)}
            className="news-context-menu"
            style={{
              left: Math.max(8, Math.min(target.x, innerWidth - 280)),
              top: Math.max(8, Math.min(target.y, innerHeight - 300)),
            }}
            onKeyDown={keys}
          >
            {(['above', 'below', 'one'] as Direction[]).map((direction) => (
              <button
                key={direction}
                role="menuitem"
                disabled={isStopped() || !!run || !range(target, direction).length}
                onMouseEnter={() => onPreview(range(target, direction).map((c) => c.id))}
                onMouseLeave={() => onPreview([])}
                onFocus={() => onPreview(range(target, direction).map((c) => c.id))}
                onBlur={() => onPreview([])}
                onClick={() => choose(direction)}
              >
                <span aria-hidden="true">{direction === 'above' ? '↑' : direction === 'below' ? '↓' : '✓'}</span>
                {labels[direction]}
              </button>
            ))}
            {target.card.viewed && (
              <button role="menuitem" disabled={isStopped() || state.busy || !!run} onClick={() => void unread()}>
                Mark as Unread
              </button>
            )}
            <hr />
            <button role="menuitem" disabled={isStopped() || state.busy || !!run} onClick={() => void reload()}>
              <span aria-hidden="true">↻</span>Reload Publication
            </button>
            {target.card.source_url ? (
              <a
                role="menuitem"
                href={target.card.source_url}
                target="_blank"
                rel="noopener noreferrer"
                onClick={() => close()}
              >
                <span aria-hidden="true">↗</span>Open in Browser
              </a>
            ) : (
              <button role="menuitem" disabled>
                <span aria-hidden="true">↗</span>Open in Browser
              </button>
            )}
            <button role="menuitem" disabled={!target.card.source_url} onClick={() => void copy()}>
              <span aria-hidden="true">⧉</span>Copy Link
            </button>
            {state.message && <p role="status">{state.message}</p>}
          </div>
        )}
        {target && confirmation && (
          <dialog
            id="news-read-dialog"
            ref={dialog}
            aria-labelledby="news-read-heading"
            onCancel={(e) => {
              e.preventDefault();
              close();
            }}
          >
            <h2 id="news-read-heading">{labels[state.direction]}?</h2>
            <p>
              Items: {confirmation.length}. Only the captured items from the current list
              {state.direction === 'one' ? '' : ', excluding this item'}.
            </p>
            <ol>
              {confirmation.map((card) => (
                <li key={card.id}>{newsTitle(card.title)}</li>
              ))}
            </ol>
            <p>The publication and its media remain available. Messages in Telegram are not marked as read.</p>
            <div className="feed-dialog-actions">
              <button id="news-read-cancel" onClick={() => close()}>
                {state.busy ? 'Close' : 'Cancel'}
              </button>
              <button
                id="news-read-confirm"
                disabled={state.busy || isStopped() || !!run}
                onClick={() => void mark(confirmation, state.direction)}
              >
                Mark as Read
              </button>
            </div>
            <p role="status">{state.message || (state.busy ? `${state.done} / ${confirmation.length}` : '')}</p>
          </dialog>
        )}
        <p className="news-action-notice" role="status" hidden={!state.notice}>
          {state.notice}
        </p>
      </>,
      document.body,
    );
  }
  const host = document.createElement('div');
  document.body.append(host);
  mountSurface(host, <Surface />);
  return {
    open(card: ReadingCard, context: NewsContext, x: number, y: number, trigger: HTMLElement) {
      if (isStopped()) return;
      close(false);
      store.set({
        target: {card, context: {key: context.key, cards: [...context.cards]}, x, y, trigger},
        confirmation: null,
        direction: 'one',
        busy: false,
        done: 0,
        message: '',
        notice: '',
        generation: store.get().generation + 1,
      });
    },
    update(context: NewsContext) {
      const state = store.get(),
        target = state.target;
      if (!target) return;
      if (
        context.key !== target.context.key ||
        (!state.confirmation &&
          JSON.stringify(context.cards.map((c) => c.id)) !== JSON.stringify(target.context.cards.map((c) => c.id)))
      )
        close(false);
    },
    close,
    stop() {
      close(false);
    },
  };
}
