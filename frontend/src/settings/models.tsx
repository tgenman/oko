import * as sdk from '../api/generated/sdk.gen';
import type {
  CodexConfigurationRequest as CodexSettings,
  CodexModelDescriptor as CodexModel,
  LocalProcessorConfigurationRequest as ProcessorConfig,
} from '../api/generated/types.gen';
import {MenusOwner, message} from './owner';
import {Page, Link, useOwner} from './editor';
import {createOperations} from './operations';
const kinds = {filter: 'Filtering', theses: 'Publication Summary'};
const entries = Object.entries(kinds) as [keyof CodexSettings, string][];
class ModelState {
  operations = createOperations();
  llama: ProcessorConfig = {endpoint: 'http://127.0.0.1:8080', model: '', local_execution: false};
  savedLlama: ProcessorConfig | null = null;
  llamaLoaded = false;
  llamaDirty = false;
  llamaRevision = 0;
  llamaMessage = '';
  llamaCheck = '';
  llamaModels: string[] = [];
  config: CodexSettings | null = null;
  saved: CodexSettings | null = null;
  loaded = false;
  revision = 0;
  saving = false;
  models: CodexModel[] = [];
  catalogSettled = false;
  catalogError = '';
  catalogLoading = false;
  choiceMessage = '';
  codexCheck = '';
  checking = false;
  constructor(readonly owner: MenusOwner) {
    owner.onPageChange.push((page) => {
      this.operations.invalidate();
      this.catalogLoading = false;
      this.checking = false;
      this.choiceMessage = '';
      this.llamaMessage = '';
      this.llamaCheck = '';
      this.codexCheck = '';
      owner.changed();
      if (['models', 'llamacpp', 'codex'].includes(page) && owner.active === 'settings' && !owner.stopped)
        void this.open();
    });
  }
  changed() {
    this.owner.changed();
  }
  async open() {
    await Promise.all([this.loadLlama(), this.loadCodex()]);
  }
  async loadLlama() {
    if (this.llamaLoaded) return;
    const action = this.operations.begin('llama-load', {abortable: true});
    try {
      const {data} = await sdk.processorConfig({client: this.owner.api.client, signal: action.signal});
      action.commit(() => {
        this.savedLlama = data.configuration;
        if (data.configuration && !this.llamaDirty) this.llama = {...data.configuration};
        this.llamaLoaded = true;
        this.changed();
      });
    } catch (error) {
      action.commit(() => {
        this.llamaMessage = message(error);
        this.changed();
      });
    }
  }
  async loadCodex() {
    if (!this.loaded) {
      const action = this.operations.begin('codex-load', {abortable: true}),
        revision = this.revision;
      try {
        const {data} = await sdk.codexState({client: this.owner.api.client, signal: action.signal});
        action.commit(() => {
          this.saved = structuredClone(data.configuration);
          if (revision === this.revision && !this.config) this.config = structuredClone(data.configuration);
          this.loaded = true;
          this.changed();
        });
      } catch (error) {
        action.commit(() => {
          this.choiceMessage = message(error);
          this.changed();
        });
      }
      if (!action.current) return;
    }
    if (!this.catalogSettled && this.owner.workAllowed) await this.catalog();
  }
  async catalog() {
    if (!this.owner.workAllowed) return;
    const action = this.operations.begin('catalog', {abortable: true});
    this.catalogLoading = true;
    this.catalogSettled = false;
    this.catalogError = '';
    this.choiceMessage = '';
    this.changed();
    try {
      const {data} = await sdk.codexModels({client: this.owner.api.client, signal: action.signal});
      action.commit(() => {
        this.models = data.models;
        this.catalogSettled = true;
        if (this.loaded && !this.config) {
          const first = this.models.find((model) => model.default) || this.models[0];
          if (first)
            this.config = {
              filter: {model: first.model, reasoning_effort: first.default_reasoning_effort, fast: false},
              theses: {model: first.model, reasoning_effort: first.default_reasoning_effort, fast: false},
            };
        }
        this.changed();
      });
    } catch (error) {
      action.commit(() => {
        this.catalogError = message(error);
        this.catalogSettled = true;
        this.changed();
      });
    } finally {
      action.commit(() => {
        this.catalogLoading = false;
        this.changed();
      });
    }
  }
  error() {
    if (!this.config) return 'Load the catalog and choose a model for each action.';
    for (const [kind, title] of entries) {
      const choice = this.config[kind],
        model = this.models.find((model) => model.model === choice.model);
      if (!model) return title + ': model is missing from the catalog.';
      if (!model.reasoning_efforts.includes(choice.reasoning_effort))
        return title + ': model does not support the selected reasoning effort.';
      if (choice.fast && !model.fast_supported) return title + ': model does not support Fast.';
    }
    return '';
  }
  editLlama(patch: Partial<ProcessorConfig>) {
    this.llama = {...this.llama, ...patch};
    this.llamaDirty = true;
    this.llamaRevision++;
    this.changed();
  }
  async saveLlama() {
    const action = this.operations.begin('llama-save'),
      revision = this.llamaRevision,
      body = {...this.llama};
    try {
      await this.owner.api.command({operation: 'processor_save'}, (headers) =>
        sdk.processorSave({client: this.owner.api.client, body, headers}),
      );
      this.savedLlama = body;
      action.commit(() => {
        this.llamaMessage =
          revision === this.llamaRevision
            ? 'Connection saved. Select llama.cpp and enable summaries for Oko, a folder or a feed.'
            : 'Connection saved. Your new input has not been saved yet.';
        this.changed();
      });
    } catch (error) {
      action.commit(() => {
        this.llamaMessage = message(error);
        this.changed();
      });
    }
  }
  async discardLlama() {
    const action = this.operations.begin('llama-discard');
    this.llamaRevision++;
    this.llamaDirty = false;
    this.llama = this.savedLlama ? {...this.savedLlama} : {endpoint: '', model: '', local_execution: false};
    this.changed();
    try {
      await this.owner.discard('processors/llamacpp', '', 'PUT');
    } catch (error) {
      action.commit(() => {
        this.llamaMessage = message(error);
        this.changed();
      });
    }
  }
  async save() {
    if (!this.owner.workAllowed) return;
    if (this.error() || this.saving || !this.config) return;
    const action = this.operations.begin('codex-save'),
      revision = this.revision,
      body = structuredClone(this.config);
    this.saving = true;
    this.changed();
    try {
      await this.owner.api.command({operation: 'codex_save'}, (headers) =>
        sdk.codexSave({client: this.owner.api.client, body, headers}),
      );
      this.saved = body;
      action.commit(() => {
        this.choiceMessage =
          revision === this.revision
            ? 'Settings saved for new work.'
            : 'Settings saved. Your new input has not been saved yet.';
        this.changed();
      });
    } catch (error) {
      action.commit(() => {
        this.choiceMessage = message(error);
        this.changed();
      });
    } finally {
      this.saving = false;
      this.changed();
    }
  }
  async discard() {
    if (this.saving) return;
    const action = this.operations.begin('codex-discard');
    this.revision++;
    this.config = structuredClone(this.saved);
    this.choiceMessage = '';
    this.changed();
    if (!this.config) await this.catalog();
    try {
      await this.owner.discard('processors/codex', '', 'PUT');
    } catch (error) {
      action.commit(() => {
        this.choiceMessage = message(error);
        this.changed();
      });
    }
  }
  async checkLlama() {
    if (!this.owner.workAllowed) return;
    const action = this.operations.begin('llama-check');
    this.llamaCheck = 'Checking…';
    this.changed();
    try {
      const {data} = await this.owner.api.command({operation: 'processor_check'}, (headers) =>
        sdk.processorCheck({client: this.owner.api.client, headers}),
      );
      action.commit(() => {
        this.llamaCheck = (data.locality === 'local' ? 'Local Model' : 'Remote Processing') + ' · ' + data.model;
        this.llamaModels = data.models;
        this.changed();
      });
    } catch (error) {
      action.commit(() => {
        this.llamaCheck = message(error);
        this.changed();
      });
    }
  }
  async checkCodex() {
    if (!this.owner.workAllowed) return;
    const action = this.operations.begin('codex-check');
    this.checking = true;
    this.codexCheck = 'Checking CLI and sign-in…';
    this.changed();
    try {
      const {data} = await this.owner.api.command({operation: 'codex_check'}, (headers) =>
        sdk.codexCheck({client: this.owner.api.client, headers}),
      );
      action.commit(() => {
        const auth: Record<string, string> = {
          chatgpt: 'signed in with ChatGPT',
          api_key: 'signed in with API key',
          missing: 'not signed in',
          unknown: 'unrecognized sign-in method',
          unchecked: 'sign-in not checked',
        };
        this.codexCheck =
          (data.version ? 'CLI ' + data.version + ' · ' : '') +
          (auth[data.auth || 'unchecked'] || auth.unknown) +
          (data.limits_checked ? '. Usage limits checked. ' : '. Usage limits not checked. ') +
          (data.state === 'available' ? 'Isolated execution available.' : data.message);
        this.changed();
      });
    } catch (error) {
      action.commit(() => {
        this.codexCheck = message(error);
        this.changed();
      });
    } finally {
      action.commit(() => {
        this.checking = false;
        this.changed();
      });
    }
  }
}
const states = new WeakMap<MenusOwner, ModelState>();
function stateFor(owner: MenusOwner) {
  let state = states.get(owner);
  if (!state) {
    state = new ModelState(owner);
    states.set(owner, state);
  }
  return state;
}
export function Models({owner}: {owner: MenusOwner}) {
  useOwner(owner);
  const state = stateFor(owner);
  return (
    <>
      <Page owner={owner} name="models" title="Models">
        <div className="settings-group">
          <Link owner={owner} title="llama.cpp" page="llamacpp" value="Custom Model" color="gray" symbol="▣" />
          <Link owner={owner} title="Codex" page="codex" value="CLI Sign-In" color="gray" symbol="✦" />
        </div>
        <p>Configure the model connection and processor selection separately.</p>
      </Page>
      <Page owner={owner} name="llamacpp" title="llama.cpp">
        <div className="settings-group setting-row">
          <label htmlFor="llamacpp-endpoint">Server Address</label>
          <input
            id="llamacpp-endpoint"
            inputMode="url"
            value={state.llama.endpoint}
            onChange={(event) => state.editLlama({endpoint: event.target.value, local_execution: false})}
          />
          <label htmlFor="llamacpp-model">Model</label>
          <input
            id="llamacpp-model"
            list="llamacpp-models"
            placeholder="Model ID or alias"
            value={state.llama.model}
            onChange={(event) => state.editLlama({model: event.target.value, local_execution: false})}
          />
          <datalist id="llamacpp-models">
            {state.llamaModels.map((model) => (
              <option key={model} value={model} />
            ))}
          </datalist>
          <label>
            On This Computer{' '}
            <input
              id="llamacpp-local"
              type="checkbox"
              role="switch"
              checked={!!state.llama.local_execution}
              onChange={(event) => state.editLlama({local_execution: event.target.checked})}
            />
          </label>
          <p>
            The server runs the model on this computer without a proxy or remote RPC. Confirm this mode again when
            changing the address or model.
          </p>
          <button className="settings-action" id="llamacpp-save" onClick={() => void state.saveLlama()}>
            Save Connection
          </button>
          <button id="llamacpp-discard" onClick={() => void state.discardLlama()}>
            Discard Change
          </button>
          <p id="llamacpp-status" role="status">
            {state.llamaMessage}
          </p>
        </div>
        <div className="settings-group setting-row">
          <button
            className="settings-action"
            id="llamacpp-check"
            disabled={!owner.workAllowed}
            onClick={() => void state.checkLlama()}
          >
            Check Availability and Mode
          </button>
          <p>This checks the saved connection. Entered values are not saved by the check.</p>
          <p id="llamacpp-check-status" role="status">
            {state.llamaCheck}
          </p>
        </div>
      </Page>
      <Page owner={owner} name="codex" title="Codex">
        <p>Uses the existing CLI sign-in. Public AI permission is required before processing.</p>
        <div id="codex-choices">
          {entries.map(([kind, title]) => {
            const choice = state.config?.[kind] || {model: '', reasoning_effort: '', fast: false},
              model = state.models.find((model) => model.model === choice.model),
              efforts = model?.reasoning_efforts || [];
            const edit = (patch: Partial<typeof choice>) => {
              if (!state.config) return;
              state.config = {...state.config, [kind]: {...choice, ...patch}};
              state.revision++;
              state.choiceMessage = '';
              state.changed();
            };
            return (
              <fieldset key={kind} className="settings-group">
                <legend>{title}</legend>
                <label>
                  Model{' '}
                  <select
                    id={'codex-' + kind + '-model'}
                    value={choice.model}
                    disabled={!state.config}
                    onChange={(event) => edit({model: event.target.value})}
                  >
                    {state.models.map((model) => (
                      <option key={model.model} value={model.model}>
                        {model.display_name + ' · ' + model.model}
                      </option>
                    ))}
                    {!state.models.some((model) => model.model === choice.model) && (
                      <option value={choice.model}>{choice.model || 'Choose Model'}</option>
                    )}
                  </select>
                </label>
                <label>
                  Reasoning Effort{' '}
                  <select
                    id={'codex-' + kind + '-effort'}
                    value={choice.reasoning_effort}
                    disabled={!state.config}
                    onChange={(event) => edit({reasoning_effort: event.target.value})}
                  >
                    {efforts.map((effort) => (
                      <option key={effort} value={effort}>
                        {effort}
                      </option>
                    ))}
                    {!efforts.includes(choice.reasoning_effort) && (
                      <option value={choice.reasoning_effort}>{choice.reasoning_effort || 'Choose Effort'}</option>
                    )}
                  </select>
                </label>
                <label>
                  Fast{' '}
                  <input
                    id={'codex-' + kind + '-fast'}
                    type="checkbox"
                    role="switch"
                    checked={!!choice.fast}
                    disabled={!state.config}
                    onChange={(event) => edit({fast: event.target.checked})}
                  />
                </label>
              </fieldset>
            );
          })}
        </div>
        <p>Fast uses more of your usage allowance. Disabled by default.</p>
        <div className="settings-group setting-row">
          <button
            className="settings-action"
            id="codex-save"
            disabled={!owner.workAllowed || state.saving || !!state.error()}
            onClick={() => void state.save()}
          >
            Save Model Selection
          </button>
          <button id="codex-discard" disabled={state.saving} onClick={() => void state.discard()}>
            Discard Change
          </button>
          <button
            className="settings-action"
            id="codex-models-refresh"
            disabled={!owner.workAllowed}
            onClick={() => void state.catalog()}
          >
            Refresh Model Catalog
          </button>
          <p id="codex-choice-status" role="status">
            {state.catalogLoading
              ? 'Loading catalog…'
              : state.catalogError ||
                state.choiceMessage ||
                state.error() ||
                'Selection applies to new work. Existing results are kept.'}
          </p>
        </div>
        <div className="settings-group setting-row">
          <button
            className="settings-action"
            id="codex-check"
            disabled={!owner.workAllowed || state.checking || owner.stopped}
            onClick={() => void state.checkCodex()}
          >
            Check CLI and Sign-In
          </button>
          <p id="codex-status" role="status">
            {state.codexCheck}
          </p>
        </div>
        <p>
          Each run is isolated by an external sandbox on macOS. Only the verified CLI build is supported; other versions
          remain unavailable until verified. Text is passed through memory and temporary files are removed after the
          task.
        </p>
      </Page>
    </>
  );
}
