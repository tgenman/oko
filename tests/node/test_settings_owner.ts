// Rule matrices use the real owner/SDK without a DOM, browser or HTTP server.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {historyProgress} from '../../frontend/src/settings/history';
import {MenusOwner} from '../../frontend/src/settings/owner';
import {createReaderApi} from '../../frontend/src/api/reader';
import type {
  HistoryRun,
  EffectiveSettingsSnapshot,
  EffectiveSettingsValues,
  RuntimeStatus,
  SettingsPatch,
} from '../../frontend/src/api/generated/types.gen';

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((ready) => {
    resolve = ready;
  });
  return {promise, resolve};
}
const status: RuntimeStatus = {
  api_version: '3.0.0',
  runtime_state: 'running',
  work_allowed: true,
  lifetime: {kind: 'explicit'},
  initial_histories: [],
  sources: [],
  ready_sources: 0,
  total_sources: 0,
  work: [{phase: 'idle'}],
  diagnostic_count: 0,
  diagnostic_persistence_error: null,
  problems: {current: [], count: 0, updated_at: '2026-10-22T00:00:00Z'},
  youtube: {
    mode: 'direct',
    address: '',
    has_password: false,
    has_username: false,
    admission: 'ready',
    retry_at: null,
    strikes: 0,
    reason: null,
  },
};
function harness(fail = false, historyReply?: (path: string) => Promise<Response | HistoryRun>) {
  const patches = new Map<string, SettingsPatch>(),
    requests: {path: string; body: SettingsPatch}[] = [];
  const sent = deferred(),
    release = deferred();
  function snapshot(path: string): EffectiveSettingsSnapshot {
    const patch = patches.get(path) || {},
      origin = {scope: 'default'} as const;
    const effective: EffectiveSettingsValues = {
      originals: {value: patch.originals ?? true, origin},
      theses: {value: patch.theses ?? true, origin},
      filter_enabled: {value: patch.filter_enabled ?? false, origin},
      prompt_filters: {value: patch.prompt_filters ?? '', origin},
      prompt_theses: {value: patch.prompt_theses ?? 'Saved prompt', origin},
    };
    const owner = path.split('/')[1]!;
    if (path.startsWith('oko/')) return {scope: 'oko', owner: 'global', effective, overrides: {}};
    if (path.startsWith('folder/')) return {scope: 'folder', owner, effective, overrides: {}};
    return {
      scope: 'feed',
      owner,
      effective,
      overrides: {},
      feed: {
        id: owner,
        title: owner,
        identity: owner,
        kind: 'rss',
        transport: 'rss',
        connection: 'ready',
        folder_id: 'folder',
        importance: 'normal',
        original_urls: ['https://source.test/feed'],
        public_ai: false,
        history: {state: 'absent'},
      },
    };
  }
  const api = createReaderApi({
    token: 'synthetic',
    origin: 'http://oko.test',
    fetch: async (url, options) => {
      const path = String(url),
        method = options?.method || 'GET';
      let body: unknown;
      if (path === '/api/v3/status') body = status;
      else if (historyReply && path === '/api/v3/subscriptions') body = {folders: [], feeds: [{id: 'yt'}]};
      else if (historyReply && (path === '/api/v3/feeds/yt/history' || path === '/api/v3/settings/feed/yt')) {
        const history = await historyReply(path);
        if (history instanceof Response) return history;
        const saved = snapshot('feed/yt');
        assert.equal(saved.scope, 'feed');
        body =
          method === 'POST'
            ? {feed_id: 'yt', history}
            : {...saved, feed: {...saved.feed, kind: 'youtube', transport: 'youtube', history}};
      } else if (path === '/api/v3/settings/feed-refresh')
        body = {value: patches.get('oko/global')?.feed_refresh_minutes ?? 15, origin: {scope: 'default'}};
      else if (path === '/api/v3/settings/telegram-http')
        body = {value: patches.get('oko/global')?.telegram_http_rps ?? 2, origin: {scope: 'default'}};
      else if (path.startsWith('/api/v3/settings/')) {
        const target = path.slice('/api/v3/settings/'.length);
        if (method === 'PATCH') {
          const patch: SettingsPatch = JSON.parse(String(options?.body));
          requests.push({path, body: patch});
          sent.resolve();
          await release.promise;
          if (fail)
            return new Response(
              JSON.stringify({
                code: 'action_invalid',
                message: 'Synthetic failure',
                details: null,
                diagnostic_id: null,
              }),
              {status: 400, headers: {'content-type': 'application/json'}},
            );
          patches.set(target, {...patches.get(target), ...patch});
        }
        body = snapshot(target);
      } else throw new Error('Unexpected request ' + method + ' ' + path);
      return new Response(JSON.stringify(body), {headers: {'content-type': 'application/json'}});
    },
  });
  const owner = new MenusOwner(api, () => {});
  return {owner, requests, sent: sent.promise, release: release.resolve};
}
const fields: {field: keyof SettingsPatch; value: string; body: SettingsPatch; global?: boolean}[] = [
  {field: 'originals', value: 'false', body: {originals: false}},
  {field: 'theses', value: 'false', body: {theses: false}},
  {field: 'prompt_filters', value: '', body: {prompt_filters: ''}},
  {field: 'prompt_theses', value: 'New prompt', body: {prompt_theses: 'New prompt'}},
  {field: 'feed_refresh_minutes', value: '30', body: {feed_refresh_minutes: 30}, global: true},
  {field: 'telegram_http_rps', value: '0.5', body: {telegram_http_rps: 0.5}, global: true},
];
// Lifecycle depends on context/reset/edit history, not on every field name.
async function checkSave(
  row: (typeof fields)[number],
  path: string,
  reset: boolean,
  edit: 'unchanged' | 'new' | 'ABA',
) {
  const h = harness(),
    {owner} = h;
  await owner.select(path);
  const key = 'setting-' + row.field,
    adjacent = row.field === 'prompt_theses' ? 'setting-prompt_filters' : 'setting-prompt_theses';
  owner.edit(path, key, row.value);
  owner.edit(path, adjacent, 'Adjacent draft');
  const body: SettingsPatch = reset ? {[row.field]: null} : row.body;
  const saving = owner.update(row.field, body, row.value);
  await h.sent;
  if (edit !== 'unchanged') owner.edit(path, key, 'Newer input');
  if (edit === 'ABA') owner.edit(path, key, row.value);
  h.release();
  await saving;
  assert.deepEqual(h.requests, [{path: '/api/v3/settings/' + path, body}]);
  assert.equal(Object.hasOwn(owner.draft(path), key), edit !== 'unchanged');
  if (edit !== 'unchanged') assert.equal(owner.draft(path)[key], edit === 'ABA' ? row.value : 'Newer input');
  assert.equal(owner.draft(path)[adjacent], 'Adjacent draft');
  assert.equal(owner.settingsMessage, 'Setting saved');
}
const prompt = fields.find((row) => row.field === 'prompt_theses')!;
for (const path of ['oko/global', 'folder/folder', 'feed/feed'])
  for (const reset of [false, true])
    for (const edit of ['unchanged', 'new', 'ABA'] as const) {
      test(`${path} prompt ${reset ? 'reset' : 'save'} preserves ${edit} and adjacent drafts`, () =>
        checkSave(prompt, path, reset, edit));
    }
// Each other field checks its wire value and reset once, without repeating the
// generic lifecycle product above for boolean, enum, text and numeric inputs.
for (const row of fields.filter((row) => row !== prompt))
  test(`${row.field} sends its saved value and reset`, async () => {
    const path = row.global ? 'oko/global' : row.field === 'theses' ? 'folder/folder' : 'feed/feed';
    await checkSave(row, path, false, 'unchanged');
    await checkSave(row, path, true, 'unchanged');
  });
for (const fail of [false, true])
  for (const next of ['oko/global', 'folder/other'])
    test(`late ${fail ? 'failure' : 'success'} cannot report into a new context ${next}`, async () => {
      const h = harness(fail),
        {owner} = h;
      await owner.select('oko/global');
      owner.edit('oko/global', 'setting-prompt_theses', 'Sent');
      const saving = owner.update('prompt_theses', {prompt_theses: 'Sent'}, 'Sent');
      await h.sent;
      await owner.select(next);
      const currentMessage = owner.settingsMessage;
      h.release();
      await saving;
      assert.equal(owner.currentPath, next);
      assert.equal(owner.settingsMessage, currentMessage);
      assert.equal(Object.hasOwn(owner.draft('oko/global'), 'setting-prompt_theses'), fail);
      assert.deepEqual(owner.draft('folder/other'), {});
    });
for (const path of ['oko/global', 'folder/folder', 'feed/feed'])
  test(`failed save and discard keep adjacent drafts in ${path}`, async () => {
    const h = harness(true),
      {owner} = h;
    await owner.select(path);
    owner.edit(path, 'setting-prompt_theses', 'Sent');
    owner.edit(path, 'setting-prompt_filters', 'Adjacent');
    const saving = owner.update('prompt_theses', {prompt_theses: 'Sent'}, 'Sent');
    await h.sent;
    h.release();
    await saving;
    assert.equal(owner.settingsMessage, 'Synthetic failure');
    assert.equal(owner.draft(path)['setting-prompt_theses'], 'Sent');
    await owner.discardField(path, 'prompt_theses');
    assert.deepEqual(owner.draft(path), {'setting-prompt_filters': 'Adjacent'});
  });

function run(run: string, count: number, loaded = count): HistoryRun {
  return {
    run,
    state: loaded === count ? 'complete' : 'discovering',
    selection: {mode: 'count', count: String(count)},
    progress: {
      loaded,
      available: count,
      viewed: 0,
      incomplete: 0,
      retrying: 0,
      unavailable: 0,
      requests: 1,
      errors: [],
      warnings: [],
      scan_complete: true,
      manifest_complete: true,
      discovery_problem: null,
    },
  };
}

test('history displays incomplete, retrying and unavailable items with their errors', () => {
  const history = run('partial', 20, 18);
  history.state = 'fetching';
  const progress = historyProgress({
    ...history,
    progress: {
      ...history.progress,
      incomplete: 2,
      retrying: 1,
      unavailable: 1,
      errors: [{material_id: 'unavailable', code: 'source_unavailable', message: 'Источник недоступен'}],
    },
  });
  for (const text of [
    'Loaded 18 of 20',
    '2 incomplete',
    '1 awaiting retry',
    '1 permanently unavailable',
    'Источник недоступен',
  ])
    assert.ok(progress.includes(text), progress);
});

for (const [name, observed, refreshed] of [
  ['old', run('old', 1), run('new', 3)],
  ['newer', run('later', 7), run('later', 7)],
  ['newer_fetched', run('later', 7), run('latest', 9)],
] as const)
  test(name + ' status during history refresh keeps the latest run', async () => {
    const pending = deferred(),
      release = deferred();
    let reads = 0;
    const {owner} = harness(false, async (path) => {
      if (path.endsWith('/history')) return run('new', 3);
      if (++reads === 1) return run('old', 1, 0);
      if (reads === 2) {
        pending.resolve();
        await release.promise;
        return name === 'newer_fetched' ? refreshed : run('new', 3);
      }
      return refreshed;
    });
    const feed = {id: 'yt'};
    await owner.select('feed/yt');
    assert.match(historyProgress(owner.getHistory(feed)), /Loaded 0 of 1/);
    const saving = owner.history(feed, 'start', '3');
    await pending.promise;
    owner.status({...status, initial_histories: [{feed_id: 'yt', history: observed}]});
    assert.deepEqual(owner.getHistory(feed), observed);
    release.resolve();
    await saving;
    assert.equal(owner.settingsMessage, 'History download started');
    assert.deepEqual(owner.getHistory(feed), refreshed);
  });

for (const failure of [false, true])
  test('late start preserves completed progress after settings ' + (failure ? 'failure' : 'success'), async () => {
    const pending = deferred(),
      release = deferred();
    let started = false;
    const {owner} = harness(false, async (path) => {
      if (path.endsWith('/history')) {
        started = true;
        pending.resolve();
        await release.promise;
        return run('current', 3, 0);
      }
      if (started) return failure ? Response.json({}, {status: 503}) : run('current', 3);
      return run('old', 1);
    });
    const feed = {id: 'yt'};
    await owner.select('feed/yt');
    const saving = owner.history(feed, 'start', '3');
    await pending.promise;
    const done = run('current', 3);
    owner.status({...status, initial_histories: [{feed_id: 'yt', history: done}]});
    assert.deepEqual(owner.getHistory(feed), done);
    release.resolve();
    await saving;
    assert.equal(owner.settingsMessage, 'History download started');
    assert.equal(owner.historyBusy('yt'), false);
    assert.deepEqual(owner.getHistory(feed), done);
  });
