import {installReadingFixtures} from './reading-fixtures';
import type {FixtureMaterial, ReplyMap} from './fixture-types.ts';
import type {CardListItem, PublicationBlock} from '../../frontend/src/api/generated/types.gen';
import {productionReader} from './http-reader.ts';
import {expect} from 'playwright/test';
import {contractFor, validate} from './contracts.ts';

async function reader() {
  const fixture = await productionReader();
  const {page, context, origin, token} = fixture;
  const schemaFailures: string[] = [];
  try {
    await context.exposeBinding('validateReaderReply', (_, url, method, status, body, alias, record = false) => {
      const name = alias || contractFor(url, method);
      if (name && status >= 200 && status < 300) {
        try {
          validate(name, body);
        } catch (error) {
          if (record) schemaFailures.push(error instanceof Error ? error.message : String(error));
          throw error;
        }
      }
    });
    await context.addInitScript(installReadingFixtures);
    await context.addInitScript(() => {
      // External transport adapter deliberately ignores cancellation: a late
      // response must be harmless even when abort cannot stop its delivery.
      // Explicit synthetic baseline: scenarios opt into this fixture factory.
      window.readerFixtures = {
        cardPage: (items) => ({items, total: items.length, next_cursor: null}),
        cardWindows: (items) => {
          for (const key of window.readerTransport.replies.keys())
            if (key.startsWith('/api/v3/cards?sort=newest&cursor=')) window.readerTransport.replies.delete(key);
          for (let start = 0; start < items.length; start++)
            for (let limit = 1; limit <= 40; limit++) {
              const query = new URLSearchParams({sort: 'newest', cursor: items[start].id, limit: String(limit)});
              window.readerTransport.replies.set('/api/v3/cards?' + query, {
                body: {
                  items: items.slice(start, start + limit),
                  total: items.length,
                  next_cursor: items[start + limit]?.id || null,
                },
              });
            }
        },
        navigationFeed: (values) => ({
          avatar_url: null,
          connection: 'ready',
          count: 0,
          has_unviewed: true,
          kind: 'rss',
          telegram_access: null,
          ...values,
        }),
        history: (values) => ({
          mode: 'count',
          count: 20,
          count_text: null,
          date: null,
          timezone: 'UTC',
          since: null,
          loaded: 0,
          viewed: 0,
          incomplete: 0,
          available: 20,
          paused: false,
          frozen: true,
          retrying: 0,
          unavailable: 0,
          errors: [],
          scan_complete: true,
          state: 'done',
          ...values,
        }),
      };
      const nativeFetch = window.fetch.bind(window);
      const replies: ReplyMap = new Map();
      const held = new Map<string, boolean>();
      const pending = new Map<string, (value: Response | Promise<Response>) => void>();
      const aliases = new Map<string, string>();
      // Transitional v2 scenario snapshots are adapted only in this synthetic
      // transport. Production HTTP acceptance verifies the real v3 envelopes.
      const history = (value: unknown): unknown => {
        if (!value || typeof value !== 'object') return {state: 'absent'};
        if ('selection' in value || ('state' in value && value.state === 'absent')) return value;
        const h = value as import('./scenario-data').History;
        const selection =
          h.mode === 'date'
            ? {mode: 'date', date: h.date, timezone: h.timezone}
            : {mode: 'count', count: h.count_text || String(h.count)};
        const progress = {
          loaded: h.loaded || 0,
          viewed: h.viewed || 0,
          incomplete: h.incomplete || 0,
          available: h.available || 0,
          retrying: h.retrying || 0,
          unavailable: h.unavailable || 0,
          requests: h.requests || 0,
          errors: (h.errors || []).map((e) => ({material_id: e.item, code: 'source_unavailable', message: e.message})),
          scan_complete: !!h.scan_complete,
          manifest_complete: !!h.frozen,
          warnings: h.warnings || [],
          discovery_problem: h.discovery_error
            ? {
                code: 'source_unavailable',
                message: h.discovery_error,
                retry_at: h.discovery_retry_at ? new Date(h.discovery_retry_at * 1000).toISOString() : null,
              }
            : null,
        };
        const state =
          h.state === 'done'
            ? 'complete'
            : h.state === 'pending'
              ? 'not_started'
              : h.state === 'selecting'
                ? 'discovering'
                : h.state === 'loading'
                  ? 'fetching'
                  : h.state;
        return {
          state,
          selection,
          progress,
          ...(state === 'not_started' ? {} : {run: h.run || 'fixture-run'}),
          ...(state === 'paused' ? {paused_phase: h.frozen ? 'fetching' : 'discovering'} : {}),
          ...(state === 'waiting' ? {reason: 'retry_scheduled', retry_at: null} : {}),
          ...(state === 'cancelled' ? {outcome: 'cancelled'} : {}),
        };
      };
      const youtube = (value: unknown) => {
        const v = value as import('./scenario-data').YouTube | undefined;
        return {
          mode: v?.mode || 'direct',
          address: v?.address || '',
          has_username: !!v?.has_username,
          has_password: !!v?.has_password,
          admission: v?.paused ? 'paused' : v?.next_at ? 'waiting' : 'ready',
          retry_at: v?.next_at ? new Date(v.next_at * 1000).toISOString() : null,
          strikes: v?.strikes || 0,
          reason: v?.reason ? 'youtube_rate_limited' : null,
        };
      };
      const v3Reply = (url: string, method: string, body: unknown): unknown => {
        if (url === '/api/v3/status' || url === '/api/v3/status/details') {
          if (body && typeof body === 'object' && 'api_version' in body && 'runtime_state' in body) return body;
          const v = body as import('./scenario-data').Status;
          const problem = (p: import('./scenario-data').Problem) => {
            const codes: Record<string, string> = {
              'codex-choice': 'processor_not_configured',
              'processor-config': 'processor_not_configured',
              'ai-permission': 'public_ai_not_allowed',
              'source-connection': 'source_unavailable',
              'material-incomplete': 'material_incomplete',
              'action-failed': 'command_failed',
              'action-unknown': 'command_outcome_unknown',
              'youtube-admission': 'youtube_rate_limited',
              'storage-unavailable': 'storage_unavailable',
            };
            const code = codes[p.code] || 'legacy_problem';
            let affected = p.objects.map<import('../../frontend/src/api/generated/types.gen').AffectedResource>((o) =>
              o.kind === 'material'
                ? {kind: 'material', material_id: o.id}
                : o.kind === 'feed'
                  ? {kind: 'feed', feed_id: o.id}
                  : {kind: 'runtime'},
            );
            const recovery: import('../../frontend/src/api/generated/types.gen').RecoveryIntent[] = [];
            const action = p.action,
              ids = p.objects.filter((o) => o.kind === 'material').map((o) => o.id);
            if (code !== 'legacy_problem' && action) {
              if (action.kind === 'settings' && (action.page === 'codex' || action.page === 'llamacpp')) {
                recovery.push({kind: 'configure_processor', processor_id: action.page});
                affected = [{kind: 'processor', processor_id: action.page}];
              } else if (action.kind === 'settings') {
                const keys = [
                  'originals',
                  'theses',
                  'prompt_theses',
                  'prompt_filters',
                  'filter_enabled',
                  'processor',
                ] as const;
                const key = keys.find((key) => 'field/' + key === action.page);
                if (key)
                  recovery.push({
                    kind: 'change_setting',
                    target:
                      action.scope === 'feed' || action.scope === 'folder'
                        ? {scope: action.scope, owner: action.id || 'fixture'}
                        : {scope: 'oko', owner: 'global'},
                    keys: [key],
                  });
              } else if (action.kind === 'collect') recovery.push({kind: 'retry_collection', target: {scope: 'all'}});
              else if (action.kind === 'retry' && ids.length)
                recovery.push({kind: 'retry_material', material_ids: ids});
              else if (action.kind === 'theses-retry' && ids.length)
                recovery.push({kind: 'retry_theses', material_ids: ids});
              else if (action.kind === 'filter-retry' && ids.length)
                recovery.push({kind: 'retry_filter', material_ids: ids});
              else if (action.kind === 'objects' && ids.length)
                recovery.push({kind: 'inspect_materials', material_ids: ids});
            }
            return {
              id: p.id,
              code,
              ...(code === 'legacy_problem' ? {raw_code: p.code} : {}),
              command_id: p.request_id || null,
              title: p.title,
              message: p.reason || p.next_step,
              consequence: p.consequence,
              affected,
              recovery: p.state === 'finished' ? [] : recovery,
              created_at: new Date(p.created_at * 1000).toISOString(),
              state: p.state,
              ...(p.state === 'finished'
                ? {finished_at: new Date((p.finished_at || p.created_at) * 1000).toISOString(), outcome: p.outcome}
                : p.state === 'retrying'
                  ? {retry_at: p.next_at ? new Date(p.next_at * 1000).toISOString() : null}
                  : {}),
            };
          };
          const current = (v.problems?.current || []).map(problem),
            recent = (v.problems?.recent || []).map(problem);
          return {
            api_version: '3.0.0',
            runtime_state: v.stopped ? 'stopped' : v.error ? 'unavailable' : 'running',
            work_allowed: !v.stopped,
            active_client_sessions: 1,
            lifetime: {kind: 'client_presence', lease_seconds: 60, grace_seconds: 60, renew_after_seconds: 20},
            initial_histories: (v.initial_histories || []).map((h) => ({feed_id: h.feed_id, history: history(h)})),
            youtube: youtube(v.youtube),
            work: !v.jobs?.some((j) => j.status === 'pending' || j.status === 'running')
              ? [{phase: 'idle'}]
              : (v.jobs || [])
                  .filter((j) => j.status === 'pending' || j.status === 'running')
                  .map((j) =>
                    j.kind === 'filter' || j.kind === 'theses'
                      ? {phase: 'processing', operation: j.kind, progress: {completed: 0, total: j.count}}
                      : {
                          phase: j.kind === 'delete' ? 'deleting' : 'collecting',
                          feed_id: null,
                          progress: {completed: 0, total: j.count},
                        },
                  ),
            sources: (v.sources || []).map((source) => ({
              feed_id: source.feed_id,
              title: source.title,
              state: source.error ? 'unavailable' : 'ready',
              reason: source.error ? 'source_unavailable' : null,
              message: source.error || null,
              gap: source.gap || null,
              changes: source.changes || null,
            })),
            ready_sources: v.ready_sources || 0,
            total_sources: v.total_sources || 0,
            problems: {
              current,
              recent,
              count: current.length,
              updated_at: new Date((v.problems?.updated_at || 0) * 1000).toISOString(),
            },
            diagnostic_count: v.debug_count || 0,
            diagnostic_persistence_error: v.debug_persistence_error || null,
            viewed_ids: v.viewed_ids || [],
          };
        }
        if (url === '/api/v3/youtube' && body && typeof body === 'object' && !('admission' in body))
          return youtube(body);
        if (url === '/api/v3/feeds/verify' && body && typeof body === 'object' && !('state' in body)) {
          const v = body as import('./scenario-data').FeedVerification;
          return v.existing
            ? {state: 'existing', existing_feed: v.existing}
            : {state: 'new', verification: v.verification, candidate: {url: v.url, title: v.title, kind: v.kind}};
        }
        if (
          url.startsWith('/api/v3/feeds/') &&
          url.endsWith('/history') &&
          body &&
          typeof body === 'object' &&
          !('history' in body)
        )
          return {feed_id: url.split('/')[4], history: history(body)};
        if (url === '/api/v3/processors/llamacpp' && method === 'GET' && body === null) return {configuration: null};
        if (!body || typeof body !== 'object') return body;
        if (url.startsWith('/api/v3/settings/') && 'effective' in body && 'overrides' in body && !('scope' in body)) {
          const [, , , , scope, owner] = url.split('/');
          const effective = Object.fromEntries(
            Object.entries(body.effective || {}).map(([key, item]) => {
              if (!item || typeof item !== 'object' || !('value' in item) || !('scope' in item)) return [key, item];
              return [
                key,
                {
                  value: item.value,
                  origin: {
                    scope: item.scope,
                    ...(item.scope === 'default' ? {} : {owner: 'owner' in item ? item.owner : 'global'}),
                  },
                },
              ];
            }),
          );
          const feed =
            ('feed' in body ? body.feed : null) ||
            replies.get('/api/v3/subscriptions')?.body?.feeds.find((f) => f.id === owner);
          return {
            scope,
            owner,
            effective,
            overrides: body.overrides,
            ...(scope === 'feed' && feed && typeof feed === 'object'
              ? {
                  feed: {
                    ...feed,
                    history:
                      'initial_history' in feed && feed.initial_history
                        ? history(feed.initial_history)
                        : {state: 'absent'},
                  },
                }
              : {}),
          };
        }
        if (url === '/api/v3/processors/llamacpp' && method === 'GET' && !('configuration' in body))
          return {configuration: body};
        if (url === '/api/v3/processors/llamacpp/check' && 'local' in body && 'model' in body && 'models' in body)
          return {locality: body.local ? 'local' : 'remote', model: body.model, models: body.models};
        if (url === '/api/v3/processors/codex' && method === 'GET' && 'config' in body)
          return {
            configuration: body.config,
            availability: {
              state: 'unavailable',
              auth: 'unchecked',
              version: null,
              local: null,
              limits_checked: false,
              quota_windows: [],
              reason: 'unavailable',
              message: '',
            },
          };
        if (url === '/api/v3/processors/codex/check' && 'available' in body)
          return {
            ...body,
            state: body.available ? 'available' : 'unavailable',
            message: 'reason' in body ? body.reason : '',
          };
        if (url === '/api/v3/diagnostics') {
          const entry = (value: unknown): unknown => {
            if (!value || typeof value !== 'object' || !('first_time' in value) || !('last_time' in value))
              return value;
            const {first_time, last_time, ...rest} = value;
            return {...rest, first_at: first_time, last_at: last_time};
          };
          if (method === 'GET' && 'groups' in body && Array.isArray(body.groups))
            return {...body, groups: body.groups.map(entry)};
          if (method === 'DELETE' && 'ok' in body)
            return body.ok
              ? {state: 'cleared'}
              : {state: 'persistence_failure', message: 'persistence_error' in body ? body.persistence_error : ''};
          if (method === 'POST' && 'ok' in body)
            return body.ok === false
              ? {state: 'persistence_failure', message: 'persistence_error' in body ? body.persistence_error : ''}
              : 'entry' in body && body.entry
                ? {state: 'accepted', entry: entry(body.entry)}
                : {state: 'ignored', reason: 'material_viewed'};
        }
        return body;
      };
      const compactStatus = (value: import('../../frontend/src/api/generated/types.gen').RuntimeStatus) => {
        const progress = (phase: string) => {
          const active = value.work_allowed && value.work.some((w) => w.phase === phase);
          return {state: active ? 'running' : 'idle', completed: active ? null : 0, total: active ? null : 0};
        };
        const {work, initial_histories, youtube, ready_sources, total_sources, problems, ...base} = value;
        return {
          ...base,
          enabled: value.runtime_state !== 'disabled',
          collection: progress('collecting'),
          processing: progress('processing'),
          problems: problems.current.map((p) => ({
            id: p.id,
            message: p.message,
            feed_id: p.affected.find((r) => r.kind === 'feed')?.feed_id ?? null,
          })),
        };
      };
      const response = async (url: string, method: string, body: unknown, status = 200) => {
        body = window.readingFixtureReply(url, method, body, status);
        if (status >= 200 && status < 300) {
          body = v3Reply(url, method, body);
          if (url === '/api/v3/status' && body && typeof body === 'object' && 'work' in body)
            body = compactStatus(body as import('../../frontend/src/api/generated/types.gen').RuntimeStatus);
        }
        await window.validateReaderReply(url, method, status, body, aliases.get(url), true);
        return new Response(JSON.stringify(body), {status, headers: {'Content-Type': 'application/json'}});
      };
      window.readerTransport = {
        replies,
        held,
        pending,
        aliases,
        native: new Set(),
        requests: [],
        release(url, body, status = 200) {
          const resolve = pending.get(url);
          if (!resolve) throw new Error('No pending reply: ' + url);
          pending.delete(url);
          held.delete(url);
          resolve(
            status === 204
              ? new Response(null, {status: 204})
              : response(
                  url,
                  window.readerTransport.requests.filter((request) => request.url === url).at(-1)?.method || 'GET',
                  body,
                  status,
                ),
          );
        },
      };
      // Conditional delivery uses the exact snapshots supplied by each scenario.
      const entityVersions = new Map<string, {version: number; json: string}>();
      async function fixtureResponse(url: string): Promise<Response> {
        if (held.has(url)) return new Promise<Response>((resolve) => pending.set(url, resolve));
        const pathname = url.split('?')[0],
          reply =
            replies.get('GET ' + url) ||
            replies.get(url) ||
            replies.get('GET ' + pathname) ||
            replies.get(pathname) ||
            (pathname === '/api/v3/status/details' ? replies.get('/api/v3/status') : undefined);
        if (!reply) throw new Error('Missing selective fixture: ' + url);
        for (const [route, next] of reply.next || []) replies.set(route, next);
        return response(url, 'GET', reply.body, reply.status || 200);
      }
      const storageId = '3f003741-d0c7-4e62-8d12-55fb652f404a';
      window.fetch = async (url, options) => {
        const key = String(url);
        window.readerTransport.requests.push({
          url: key,
          method: options?.method || 'GET',
          body: options?.body ? JSON.parse(String(options.body)) : null,
        });
        if (window.readerTransport.native.has(key)) return nativeFetch(url, options);
        if (new URL(key, 'http://localhost').pathname === '/api/v3/cards' && (options?.method || 'GET') === 'GET') {
          const query = new URL(key, 'http://localhost').searchParams,
            p = new URLSearchParams({sort: query.get('sort') || 'newest'});
          for (const name of ['folder', 'feed', 'show_hidden', 'cursor'])
            if (query.has(name) && (name !== 'show_hidden' || query.get(name) === 'true'))
              p.set(name, query.get(name)!);
          if (query.has('cursor')) p.set('limit', query.get('limit') || '40');
          const route = '/api/v3/cards?' + p;
          if (held.has(route)) return new Promise((resolve) => pending.set(route, resolve));
          const reply =
            replies.get('GET ' + route) ||
            replies.get(route) ||
            (p.toString() === 'sort=newest' ? replies.get('/api/v3/cards') : undefined);
          if (!reply) throw new Error('Missing card page fixture: ' + route);
          for (const [target, next] of reply.next || []) replies.set(target, next);
          return response(key, 'GET', reply.body, reply.status || 200);
        }
        if (key === '/api/v3/cards/read' && options?.method === 'POST') {
          if (held.has(key)) return new Promise((resolve) => pending.set(key, resolve));
          const reply = replies.get('POST ' + key) || replies.get(key);
          if (reply && (reply.status || 200) >= 400) return response(key, 'POST', reply.body, reply.status);
          for (const [route, next] of reply?.next || []) replies.set(route, next);
          return new Response(null, {status: 204});
        }
        if (/^\/api\/v3\/publication\/[^/]+$/.test(key)) {
          const id = key.split('/')[4],
            snapshot = await fixtureResponse('/api/v3/publication/' + id);
          if (!snapshot.ok) return snapshot;
          const body = await snapshot.json();
          const json = JSON.stringify(body),
            old = entityVersions.get('publication/' + id),
            version = old ? (old.json === json ? old.version : old.version + 1) : 1;
          entityVersions.set('publication/' + id, {version, json});
          const etag = '"' + version + '"';
          if (new Headers(options?.headers).get('If-None-Match') === etag)
            return new Response(null, {status: 304, headers: {ETag: etag}});
          const result = await response(key, 'GET', body);
          result.headers.set('ETag', etag);
          return result;
        }
        if (key === '/api/v3/navigation') {
          const snapshot = await fixtureResponse('/api/v3/navigation');
          if (!snapshot.ok) return snapshot;
          const body = await snapshot.json();
          const json = JSON.stringify(body),
            old = entityVersions.get('navigation/subject'),
            version = old ? (old.json === json ? old.version : old.version + 1) : 1;
          entityVersions.set('navigation/subject', {version, json});
          const etag = '"' + version + '"';
          if (new Headers(options?.headers).get('If-None-Match') === etag)
            return new Response(null, {status: 304, headers: {ETag: etag}});
          const result = await response(key, 'GET', body);
          result.headers.set('ETag', etag);
          return result;
        }
        if (key === '/api/v3/status' || key === '/api/v3/status/details') {
          const snapshot = await fixtureResponse(key);
          if (!snapshot.ok) return snapshot;
          const body = await snapshot.json();
          const json = JSON.stringify(body),
            old = entityVersions.get(key),
            version = old ? (old.json === json ? old.version : old.version + 1) : 1;
          entityVersions.set(key, {version, json});
          const etag = '"' + version + '"';
          if (new Headers(options?.headers).get('If-None-Match') === etag)
            return new Response(null, {status: 304, headers: {ETag: etag, 'X-Oko-Storage-Id': storageId}});
          const result = await response(key, 'GET', body);
          result.headers.set('ETag', etag);
          result.headers.set('X-Oko-Storage-Id', storageId);
          return result;
        }
        if (held.has(key)) return new Promise((resolve) => pending.set(key, resolve));
        const method = options?.method || 'GET',
          pathname = key.split('?')[0];
        const reply =
          replies.get(method + ' ' + key) ||
          replies.get(key) ||
          replies.get(method + ' ' + pathname) ||
          replies.get(pathname);
        if (reply) {
          for (const [route, next] of reply.next || []) replies.set(route, next);
          if (reply.base64)
            return new Response(
              Uint8Array.from(atob(reply.base64), (c) => c.charCodeAt(0)),
              {headers: {'Content-Type': reply.mime || 'application/octet-stream'}},
            );
          return response(key, method, reply.body, reply.status || 200);
        }
        return nativeFetch(url, options);
      };
      const created = URL.createObjectURL.bind(URL),
        revoked = URL.revokeObjectURL.bind(URL);
      window.browserResources = {created: [], revoked: []};
      URL.createObjectURL = (blob) => {
        const url = created(blob);
        window.browserResources.created.push(url);
        return url;
      };
      URL.revokeObjectURL = (url) => {
        window.browserResources.revoked.push(url);
        revoked(url);
      };
    });
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(error.message));
    async function start(
      materials: FixtureMaterial[],
      target = page,
      pages: Record<string, import('../../frontend/src/api/generated/types.gen').CardPage> = {},
    ) {
      await target.addInitScript(
        ({materials, cards, metadata, pages}) => {
          const t = window.readerTransport;
          t.replies.set('/api/v3/status', {
            body: {stage: 'Готово', errors: [], sources: [], ready_sources: 1, total_sources: 1},
          });
          t.replies.set('/api/v3/folders', {body: [{id: 'f', title: 'Тема', count: 0}]});
          t.replies.set('/api/v3/navigation', {
            body: {
              total: 0,
              folders: [...new Set(['f', ...metadata.map((m) => m.folder_id)])].map((id) => ({
                id,
                title: id === 'f' ? 'Тема' : id,
                count: 0,
                feeds: [
                  ...new Map(
                    materials.flatMap((m, i) =>
                      metadata[i].folder_id === id
                        ? [
                            [
                              m.feed_id,
                              window.readerFixtures.navigationFeed({
                                id: m.feed_id,
                                title: metadata[i].feed_title || m.feed_id,
                              }),
                            ] as const,
                          ]
                        : [],
                    ),
                  ).values(),
                ],
              })),
            },
          });
          t.replies.set('/api/v3/processors/codex', {body: {config: null}});
          t.replies.set('/api/v3/youtube', {
            body: {
              mode: 'direct',
              address: '',
              has_password: false,
              has_username: false,
              paused: false,
              next_at: 0,
              strikes: 0,
              reason: '',
            },
          });
          t.replies.set('/api/v3/processors/codex/models', {body: {models: []}});
          const settings = {
            originals: true,
            theses: true,
            prompt_theses: 'Тезисы',
            prompt_filters: '',
            filter_enabled: false,
            processor: 'codex',
          };
          t.replies.set('/api/v3/settings/oko/global', {
            body: {
              overrides: {},
              effective: Object.fromEntries(
                Object.entries(settings).map(([key, value]) => [key, {value, scope: 'oko', owner: 'global'}]),
              ),
            },
          });
          t.replies.set('/api/v3/cards', {
            body: {items: cards.slice(0, 40), total: cards.length, next_cursor: cards[40]?.id || null},
          });
          for (const [route, body] of Object.entries(pages)) t.replies.set(route, {body});
          for (const material of materials) t.replies.set('/api/v3/publication/' + material.id, {body: material});
        },
        {
          materials,
          cards: materials.map(card),
          metadata: materials.map((m) => {
            const v = fixtureMetadata.get(m);
            return {folder_id: v?.folder_id || 'f', feed_title: v?.feed_title};
          }),
          pages,
        },
      );
      await target.goto(origin + '/#token=' + token);
      await expect(target.locator('#cards button')).toHaveCount(Math.min(40, materials.length));
    }
    return {
      ...fixture,
      errors,
      start,
      async close() {
        await fixture.close();
        expect(schemaFailures).toEqual([]);
      },
    };
  } catch (error) {
    await fixture.close();
    throw error;
  }
}
type FixtureMetadata = {folder_id: string; feed_title?: string; card: CardListItem};
const fixtureMetadata = new WeakMap<FixtureMaterial, FixtureMetadata>();
function card(value: FixtureMaterial): CardListItem {
  const metadata = fixtureMetadata.get(value);
  if (!metadata) throw new Error('Publication fixture has no explicitly prepared card');
  return structuredClone(metadata.card);
}
type Provenance =
  | {kind: 'unknown'; reason: 'not_recorded'}
  | {kind: 'codex'; model: string; reasoning_effort: string; fast: boolean}
  | {kind: 'local'; processor_id: 'llamacpp'; model: {state: 'known'; name: string} | {state: 'unknown'}};
type PublicationReference = {material_id: string; source_url: string};
type FixtureInput = Partial<FixtureMaterial> & {
  folder_id?: string;
  feed_title?: string;
  card?: Partial<CardListItem>;
  description?: string;
  reply_preview?: {author: string | null; text: string; source_url: string | null} | null;
  text?: string;
  revision_id?: string | null;
  availability?: 'available' | 'pending';
  loading?: boolean;
  completeness?: {state: string; reason?: string; message?: string} | null;
  filter?: {
    state: 'disabled' | 'pending' | 'processing' | 'ready' | 'error';
    error: string | null;
    result: {hidden: boolean; reason: string; text: string; removed: string[]; provenance: Provenance} | null;
  };
  theses?: {
    state: 'disabled' | 'pending' | 'processing' | 'ready' | 'error';
    error: string | null;
    result: {points: string[]; references: PublicationReference[][]; provenance: Provenance} | null;
  };
};
function material(id: string, extra: FixtureInput = {}): FixtureMaterial {
  const {
    folder_id = 'f',
    feed_title,
    card: cardOverrides,
    description,
    reply_preview,
    text,
    revision_id,
    availability,
    loading,
    completeness,
    filter,
    theses,
    ...overrides
  } = extra;
  const feed = overrides.feed_id || 'feed',
    url = overrides.source_url || 'https://example.org/' + id;
  const title = overrides.title || id,
    published = overrides.published_at === undefined ? new Date(100000).toISOString() : overrides.published_at;
  const blocks: PublicationBlock[] = [];
  if (reply_preview) blocks.push({type: 'quote', ...reply_preview});
  if (description) blocks.push({type: 'text', role: 'description', text: description});
  if (text !== '') blocks.push({type: 'text', role: 'body', text: text ?? 'Текст ' + id});
  const legacySummary = theses?.result;
  const legacyFilter = filter?.result;
  const filtered = legacyFilter
    ? {
        hidden: legacyFilter.hidden,
        reason: legacyFilter.reason,
        removed: legacyFilter.removed.map((text, index) => ({publication_id: id, block_index: index, text})),
        blocks: legacyFilter.hidden ? [] : [{type: 'text' as const, role: 'body' as const, text: legacyFilter.text}],
      }
    : {};
  const summarized = legacySummary
    ? {
        points: legacySummary.points.map((text, index) => ({
          text,
          source_publication_ids: (legacySummary.references[index] || []).map((ref) => ref.material_id),
        })),
      }
    : {};
  const origin = legacySummary?.provenance;
  const summaryMetadata =
    origin?.kind === 'codex'
      ? {
          summary: {
            processor: 'codex',
            model: origin.model,
            parameters: {reasoning_effort: origin.reasoning_effort, fast: origin.fast},
          },
        }
      : origin?.kind === 'local'
        ? {summary: {processor: origin.processor_id, model: origin.model.state === 'known' ? origin.model.name : null}}
        : {};
  const summaryJobs: FixtureMaterial['jobs'] =
    theses && theses.state !== 'disabled'
      ? [
          {
            operation: 'theses',
            object_id: id,
            status:
              theses.state === 'processing'
                ? 'running'
                : theses.state === 'ready'
                  ? 'done'
                  : theses.state === 'error'
                    ? 'failed'
                    : 'pending',
            reason_code: null,
            reason_message: theses.error,
            retry_at: null,
          },
        ]
      : [];
  const filterJobs: FixtureMaterial['jobs'] =
    filter && filter.state !== 'disabled'
      ? [
          {
            operation: 'filter',
            object_id: id,
            status:
              filter.state === 'processing'
                ? 'running'
                : filter.state === 'ready'
                  ? 'done'
                  : filter.state === 'error'
                    ? 'failed'
                    : 'pending',
            reason_code: null,
            reason_message: filter.error,
            retry_at: null,
          },
        ]
      : [];
  const row: CardListItem = {
    id,
    title,
    feed_id: feed,
    published_at: published,
    source_url: url,
    preview_url: null,
    loading: false,
    hidden: false,
    external_attachment_kinds: [],
    ...cardOverrides,
  };
  const value: FixtureMaterial = {
    id,
    title,
    feed_id: feed,
    published_at: published,
    source_url: url,
    platform: 'rss',
    external_id: id,
    status: availability === 'pending' ? 'pending_collection' : 'ready',
    discovered_at: new Date(100000).toISOString(),
    media_ids: [],
    content: {blocks},
    filtered_content: filtered,
    summarized_content: summarized,
    processing_metadata: summaryMetadata,
    linked_publications: [],
    jobs: [...filterJobs, ...summaryJobs],
    media: [],
    ...overrides,
  };
  fixtureMetadata.set(value, {folder_id, feed_title, card: row});
  return value;
}
export {reader, material, card, expect};

export type ReaderFixture = Awaited<ReturnType<typeof reader>>;
