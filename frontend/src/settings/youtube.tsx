import {useState} from 'react';
import * as sdk from '../api/generated/sdk.gen';
import type {YouTubeState as YouTube} from '../api/generated/types.gen';
import {createOperations} from './operations';
import {MenusOwner, message} from './owner';
import {Page, useOwner} from './editor';
class YouTubeOwner {
  operations = createOperations();
  dirty = new Set<string>();
  saving = false;
  loaded = false;
  saved: YouTube | null = null;
  current: YouTube | null = null;
  mode: 'direct' | 'proxy' = 'direct';
  address = '';
  username = '';
  password = '';
  clear = false;
  status = '';
  constructor(readonly owner: MenusOwner) {
    owner.onPageChange.push((page) => {
      this.operations.invalidate();
      this.status = '';
      if (page === 'youtube' || page === 'settings-open') void this.open();
    });
  }
  change() {
    this.owner.changed();
  }
  fill(config: YouTube) {
    if (!this.dirty.has('mode')) this.mode = config.mode;
    if (!this.dirty.has('address')) this.address = config.address;
  }
  async open() {
    if (this.saving) return;
    const action = this.operations.begin('load', {abortable: true});
    try {
      const {data} = await sdk.youtubeSettings({client: this.owner.api.client, signal: action.signal});
      action.commit(() => {
        this.saved = this.current = this.owner.youtube = data;
        this.fill(data);
        this.loaded = true;
        this.change();
      });
    } catch (error) {
      action.commit(() => {
        this.status = message(error);
        this.change();
      });
    }
  }
  async save() {
    if (this.saving || this.owner.stopped || !this.loaded) return;
    this.saving = true;
    this.owner.invalidateStatus();
    this.operations.begin('load');
    const action = this.operations.begin('save');
    const sent = {
      mode: this.mode,
      address: this.address,
      username: this.username,
      password: this.password,
      clear: this.clear,
    };
    this.change();
    try {
      const {data} = await this.owner.api.command({operation: 'youtube_configure'}, (headers) =>
        sdk.youtubeConfigure({
          client: this.owner.api.client,
          headers,
          body: {
            mode: sent.mode,
            address: sent.address,
            credentials: sent.clear
              ? {action: 'clear'}
              : sent.username || sent.password
                ? {action: 'replace', username: sent.username, password: sent.password}
                : {action: 'keep'},
          },
        }),
      );
      this.owner.invalidateStatus();
      this.owner.youtube = data;
      this.saved = data;
      for (const key of ['mode', 'address', 'username', 'password', 'clear'] as const)
        if (this[key] === sent[key]) {
          this.dirty.delete(key);
          if (key === 'clear') this.clear = false;
          else if (key === 'username' || key === 'password') this[key] = '';
        }
      action.commit(() => {
        this.fill(data);
        this.current = this.owner.youtube = data;
        this.status = 'Settings saved';
        this.change();
      });
    } catch (error) {
      action.commit(() => {
        this.status = message(error);
        this.change();
      });
    } finally {
      this.saving = false;
      this.change();
    }
  }
  async discard() {
    if (this.saving || !this.saved) return;
    const action = this.operations.begin('discard');
    this.dirty.clear();
    this.username = this.password = '';
    this.clear = false;
    this.fill(this.saved);
    this.change();
    try {
      await this.owner.discard('youtube', '', 'PATCH');
    } catch (error) {
      action.commit(() => {
        this.status = message(error);
        this.change();
      });
    }
  }
}
export function YouTubeSummary({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  const config = owner.youtube;
  return (
    <>{config?.admission === 'paused' ? 'Paused' : config?.mode === 'proxy' ? 'Via Proxy' : config ? 'Direct' : ''}</>
  );
}
export function YouTubeSettings({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  const [state] = useState(() => new YouTubeOwner(owner));
  const change = (key: 'mode' | 'address' | 'username' | 'password' | 'clear', effect: () => void) => {
    effect();
    state.dirty.add(key);
    state.change();
  };
  const config = owner.youtube || state.current;
  return (
    <Page owner={owner} name="youtube" title="YouTube Subtitles">
      <div className="settings-group setting-row">
        <p id="youtube-connection">
          {config?.mode === 'proxy' ? 'Subtitle proxy: ' + config.address : 'Direct connection'}
        </p>
        <p id="youtube-pause" role="status">
          {config?.admission === 'paused'
            ? 'Subtitle downloads paused. ' +
              config.reason +
              '. Next attempt no earlier than ' +
              new Date(config.retry_at || 0).toLocaleString()
            : 'Subtitles: at most one download every 10 seconds.'}
        </p>
      </div>
      <div className="settings-group setting-row">
        <label>
          Connection
          <select
            id="youtube-mode"
            value={state.mode}
            onChange={(event) =>
              change('mode', () => {
                state.mode = event.target.value === 'proxy' ? 'proxy' : 'direct';
              })
            }
          >
            <option value="direct">Direct</option>
            <option value="proxy">Via Proxy</option>
          </select>
        </label>
      </div>
      <div id="youtube-proxy-fields" hidden={state.mode !== 'proxy'}>
        <div className="settings-group setting-row">
          <label>
            HTTP/HTTPS Proxy Address
            <input
              id="youtube-address"
              placeholder="http://proxy.example:8080"
              autoComplete="off"
              value={state.address}
              onChange={(event) =>
                change('address', () => {
                  state.address = event.target.value;
                })
              }
            />
          </label>
          <label>
            Username
            <input
              id="youtube-username"
              autoComplete="off"
              placeholder={state.saved?.has_username ? 'Username saved' : 'Not Set'}
              value={state.username}
              onChange={(event) =>
                change('username', () => {
                  state.username = event.target.value;
                })
              }
            />
          </label>
          <label>
            Password
            <input
              type="password"
              id="youtube-password"
              autoComplete="new-password"
              placeholder={state.saved?.has_password ? 'Password saved' : 'Not Set'}
              value={state.password}
              onChange={(event) =>
                change('password', () => {
                  state.password = event.target.value;
                })
              }
            />
          </label>
          <label>
            <span>Remove saved username and password when saving</span>
            <input
              type="checkbox"
              id="youtube-clear"
              checked={state.clear}
              onChange={(event) =>
                change('clear', () => {
                  state.clear = event.target.checked;
                })
              }
            />
          </label>
        </div>
        <p className="settings-note">
          Empty fields keep the saved credentials. To replace them, enter the username and password together; an empty
          field in the new pair removes that value. To remove both, check the option above and save the connection.
        </p>
      </div>
      <p className="settings-note">The proxy is used only for subtitles. Saving does not run a YouTube check.</p>
      <button
        className="settings-action"
        id="youtube-save"
        disabled={state.saving || owner.stopped || !state.loaded}
        onClick={() => void state.save()}
      >
        Save Connection
      </button>
      <button id="youtube-discard" onClick={() => void state.discard()}>
        Discard Change
      </button>
      <p id="youtube-message" role="status">
        {state.status}
      </p>
    </Page>
  );
}
