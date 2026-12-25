import {useState} from 'react';
import * as connections from '../api/generated/sdk.gen';
import type {HistoryCountSelection, NewFeedVerification} from '../api/generated/types.gen';
import {MenusOwner, message} from './owner';
import {useOwner} from './editor';
import {type Operation} from './operations';
export type Selection = {mode: 'count'; count: string};
export const initial = (): Selection => ({mode: 'count', count: '20'});
export function selection(value: Selection, prefix: string): HistoryCountSelection | null {
  const input = document.getElementById(prefix + '-history-count') as HTMLInputElement;
  input.setCustomValidity(/^[1-9][0-9]*$/.test(value.count) ? '' : 'Enter a whole number of publications, at least 1');
  if (!input.reportValidity()) return null;
  return {mode: 'count', count: value.count};
}
export function HistoryFields({
  prefix,
  value,
  onChange,
  disabled = false,
  hidden = false,
}: {
  prefix: string;
  value: Selection;
  onChange: (value: Selection) => void;
  disabled?: boolean;
  hidden?: boolean;
}) {
  return (
    <fieldset id={prefix + '-history'} disabled={disabled} hidden={hidden}>
      <legend>Initial History</legend>
      <label>
        Latest Publications
        <input
          id={prefix + '-history-count'}
          type="number"
          min={1}
          step={1}
          required
          value={value.count}
          onChange={(event) => onChange({...value, count: event.target.value})}
        />
      </label>
    </fieldset>
  );
}
export function FolderPicker({
  owner,
  prefix,
  value,
  newValue,
  onChange,
  onNew,
  disabled = false,
}: {
  owner: MenusOwner;
  prefix: string;
  value: string;
  newValue: string;
  onChange: (value: string) => void;
  onNew: (value: string) => void;
  disabled?: boolean;
}) {
  const titles = [...new Set(owner.subscriptions.folders.map((folder) => folder.title))].sort((a, b) =>
    a.localeCompare(b, undefined, {sensitivity: 'base'}),
  );
  return (
    <>
      <label>
        Folder
        <select
          id={prefix + '-folder'}
          value={value}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
        >
          {titles.map((title) => (
            <option key={title} value={title}>
              {title}
            </option>
          ))}
          <option value="">Create New…</option>
        </select>
      </label>
      <label id={prefix + '-folder-new-label'} hidden={value !== ''}>
        New Folder Name
        <input
          id={prefix + '-folder-new'}
          required
          maxLength={200}
          disabled={disabled || value !== ''}
          value={newValue}
          onChange={(event) => {
            event.target.setCustomValidity('');
            onNew(event.target.value);
          }}
        />
      </label>
    </>
  );
}
export function validFolder(prefix: string, folder: string, newFolder: string) {
  if (folder) return true;
  const input = document.getElementById(prefix + '-folder-new') as HTMLInputElement;
  input.setCustomValidity(newFolder.trim() ? '' : 'Enter a folder name.');
  return input.reportValidity();
}
export async function selected(owner: MenusOwner, feed: {id: string}, context: Operation) {
  owner.onChanged();
  await owner.refresh();
  await context.commit(() => owner.open('feeds', null, 'feed/' + feed.id));
}
class RSSOwner {
  url = '';
  title = '';
  folder = '';
  newFolder = '';
  history = initial();
  checked: NewFeedVerification | null = null;
  pending = false;
  saving = false;
  generation = 0;
  controller: AbortController | null = null;
  status = '';
  constructor(readonly owner: MenusOwner) {}
  change() {
    this.owner.changed();
  }
  reset() {
    this.generation++;
    this.controller?.abort();
    this.checked = null;
    this.pending = false;
    this.status = '';
    this.change();
  }
  async check() {
    if (this.pending || !this.owner.workAllowed || this.owner.stopped || !this.url.trim()) return;
    const input = document.getElementById('rss-url') as HTMLInputElement;
    if (!input.reportValidity()) return;
    const context = this.owner.menuOperations.capture(),
      stamp = ++this.generation;
    this.checked = null;
    this.pending = true;
    this.controller = new AbortController();
    this.status = 'Checking feed…';
    this.change();
    try {
      const {data} = await connections.verifyFeed({
        client: this.owner.api.client,
        body: {url: this.url.trim()},
        signal: this.controller.signal,
      });
      if (stamp !== this.generation || !this.owner.workAllowed || this.owner.stopped || !context.current) return;
      if (data.state === 'existing') {
        await selected(this.owner, data.existing_feed, context);
        if (stamp !== this.generation || this.owner.stopped) return;
        this.status = 'Already added: ' + data.existing_feed.title;
      } else {
        this.checked = data;
        this.title = data.candidate.title;
        this.status = data.candidate.kind === 'youtube' ? 'YouTube feed verified' : 'RSS/Atom feed verified';
      }
    } catch (error) {
      if (stamp === this.generation && !this.owner.stopped && !(error instanceof Error && error.name === 'AbortError'))
        context.commit(() => {
          this.status = message(error);
        });
    } finally {
      if (stamp === this.generation) {
        this.pending = false;
        this.change();
      }
    }
  }
  async add() {
    if (!this.checked || this.pending || this.owner.stopped) return;
    const history = selection(this.history, 'rss');
    if (!history || !validFolder('rss', this.folder, this.newFolder)) return;
    const context = this.owner.menuOperations.capture(),
      stamp = this.generation,
      preview = this.checked,
      sent = {title: this.title, folder: this.folder, newFolder: this.newFolder, history: {...this.history}};
    this.pending = this.saving = true;
    this.status = 'Adding…';
    this.change();
    try {
      const {data} = await this.owner.api.command({operation: 'add_feed'}, (headers) =>
        connections.addFeed({
          headers,
          client: this.owner.api.client,
          body: {
            url: preview.candidate.url,
            verification: preview.verification,
            title: this.title.trim(),
            folder: (this.folder || this.newFolder).trim(),
            initial_history: history,
          },
        }),
      );
      if (stamp !== this.generation || this.owner.stopped) return;
      const newer =
        this.title !== sent.title ||
        this.folder !== sent.folder ||
        this.newFolder !== sent.newFolder ||
        JSON.stringify(this.history) !== JSON.stringify(sent.history);
      if (!newer) {
        this.url = this.title = this.newFolder = '';
        this.folder = '';
        this.history = initial();
        this.saving = false;
        this.reset();
      } else {
        if (this.title === sent.title) this.title = '';
        if (this.folder === sent.folder) this.folder = '';
        if (this.newFolder === sent.newFolder) this.newFolder = '';
        if (JSON.stringify(this.history) === JSON.stringify(sent.history)) this.history = initial();
        this.status = 'Feed added';
      }
      await selected(this.owner, data, context);
    } catch (error) {
      if (stamp === this.generation && !this.owner.stopped)
        context.commit(() => {
          this.status = message(error);
        });
    } finally {
      if (stamp === this.generation) {
        this.pending = this.saving = false;
        this.change();
      }
    }
  }
}
export function RSS({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  const [state] = useState(() => new RSSOwner(owner));
  const edit = (effect: () => void) => {
    effect();
    state.change();
  };
  return (
    <div role="tabpanel" aria-labelledby="add-rss-tab" id="rss-connection" hidden={owner.tab !== 'rss'}>
      <form
        id="rss-form"
        onSubmit={(event) => {
          event.preventDefault();
          void state.add();
        }}
      >
        <label>
          RSS/Atom Feed URL
          <input
            id="rss-url"
            type="url"
            required
            maxLength={4000}
            placeholder="https://example.org/feed.xml"
            value={state.url}
            disabled={!owner.workAllowed || owner.stopped || state.saving}
            onChange={(event) => {
              state.url = event.target.value;
              state.reset();
            }}
          />
        </label>
        <button
          id="rss-check"
          type="button"
          disabled={!owner.workAllowed || owner.stopped || state.pending || !state.url.trim()}
          onClick={() => void state.check()}
        >
          Check Feed
        </button>
        <div id="rss-checked-fields" hidden={!state.checked}>
          <label>
            Name
            <input
              id="rss-title"
              required
              maxLength={200}
              disabled={!state.checked}
              value={state.title}
              onChange={(event) =>
                edit(() => {
                  state.title = event.target.value;
                })
              }
            />
          </label>
          <FolderPicker
            owner={owner}
            prefix="rss"
            value={state.folder}
            newValue={state.newFolder}
            disabled={!state.checked}
            onChange={(value) =>
              edit(() => {
                state.folder = value;
              })
            }
            onNew={(value) =>
              edit(() => {
                state.newFolder = value;
              })
            }
          />
          <HistoryFields
            prefix="rss"
            value={state.history}
            onChange={(value) =>
              edit(() => {
                state.history = value;
              })
            }
          />
          <p id="rss-history-warning" hidden={state.checked?.candidate.kind !== 'youtube'}>
            The latest N regular videos and recorded streams, excluding Shorts. Dates may be missing for older videos.
          </p>
          <p>
            YouTube feeds are detected automatically. Summaries are enabled by default; available subtitles are
            requested for YouTube.
          </p>
          <button
            id="rss-add"
            type="submit"
            disabled={!owner.workAllowed || owner.stopped || state.pending || !state.checked}
          >
            Add Feed
          </button>
        </div>
        <p id="rss-message" role="status">
          {state.status}
        </p>
      </form>
    </div>
  );
}
