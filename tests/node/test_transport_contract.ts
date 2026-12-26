import assert from 'node:assert/strict';
// Fetch/SDK rules do not require a DOM, reader server or browser.
import type {ReaderError} from '../../frontend/src/api/errors';
interface TransportRequest {
  path?: RequestInfo | URL;
  url?: RequestInfo | URL;
  method?: string;
  cache?: RequestCache;
  keepalive?: boolean;
  authorization: string | null | undefined;
  contentType?: string;
  body?: BodyInit | null;
  signal?: boolean;
}
import {test} from 'node:test';
import {createReaderApi, createTransport, operations} from '../../frontend/src/api/transport';
import {expect} from 'playwright/test';

test('generated SDK preserves binary media and its diagnostic HTTP failures', async () => {
  const reply = await (async () => {
    const requests: TransportRequest[] = [];
    const api = createReaderApi({
      token: 'binary-session',
      origin: 'http://oko.test',
      fetch: async (path, options) => {
        requests.push({path, authorization: new Headers(options!.headers).get('Authorization')});
        if (String(path).endsWith('missing.txt'))
          return new Response('{"detail":"Медиа недоступно"}', {
            status: 404,
            headers: {'Content-Type': 'application/json', 'X-Oko-Error': 'binary-diagnostic'},
          });
        return new Response(new Uint8Array([0, 255, 10]), {
          headers: {'Content-Type': 'text/plain', 'Content-Disposition': 'inline'},
        });
      },
    });
    const result = await operations.attachment({client: api.client, path: {item: 'synthetic', name: 'media-0.txt'}});
    let failure;
    try {
      await operations.attachment({client: api.client, path: {item: 'synthetic', name: 'missing.txt'}});
    } catch (caught) {
      const error = caught as ReaderError;
      failure = {message: error.message, confirmed: error.confirmed, diagnosticId: error.diagnosticId};
    }
    return {
      bytes: Array.from(new Uint8Array(await result.data.arrayBuffer())),
      disposition: result.response.headers.get('Content-Disposition'),
      requests,
      failure,
    };
  })();
  expect(reply.bytes).toEqual([0, 255, 10]);
  expect(reply.disposition).toBe('inline');
  expect(reply.requests).toHaveLength(2);
  expect(reply.requests.every((request) => request.authorization === 'Bearer binary-session')).toBe(true);
  expect(reply.failure).toEqual({message: 'Медиа недоступно', confirmed: true, diagnosticId: 'binary-diagnostic'});
});

test('reader transport shares authorization and preserves JSON, media and closing request rules', async () => {
  const result = await (async () => {
    const requests: TransportRequest[] = [];
    const controller = new AbortController();
    const transport = createTransport({
      token: 'transport-session',
      origin: 'http://oko.test',
      fetch: async (url, options) => {
        requests.push({
          url,
          method: options!.method,
          cache: options!.cache,
          keepalive: options!.keepalive,
          authorization: new Headers(options?.headers).get('Authorization') ?? undefined,
          contentType: new Headers(options?.headers).get('Content-Type') || undefined,
          body: options!.body,
          signal: options!.signal === controller.signal,
        });
        return new Response('{"saved":true}', {headers: {'Content-Type': 'application/json'}});
      },
    });
    const saved = await transport.json('/api/v3/settings/feed/f', 'PATCH', {theses: false}, controller.signal);
    await transport.media('/api/v3/materials/a/media/image', controller.signal, 'no-store');
    await transport.media('https://other.test/image');
    await transport.close('/api/v3/tabs/tab/close');
    const unavailable = createTransport({
      token: 'session',
      origin: 'http://oko.test',
      fetch: async () =>
        new Response('{\"detail\":\"Медиа недоступно\"}', {status: 503, headers: {'X-Oko-Error': 'media-diagnostic'}}),
    });
    const media = await unavailable.media('/api/v3/image');
    return {
      saved,
      requests,
      media: {ok: media.ok, status: media.status, diagnosticId: media.headers.get('X-Oko-Error')},
    };
  })();
  expect(result.saved).toEqual({saved: true});
  expect(result.media).toEqual({ok: false, status: 503, diagnosticId: 'media-diagnostic'});
  expect(result.requests[0]).toEqual({
    url: '/api/v3/settings/feed/f',
    method: 'PATCH',
    cache: 'no-store',
    authorization: 'Bearer transport-session',
    contentType: 'application/json',
    body: '{"theses":false}',
    signal: true,
  });
  expect(result.requests[1]).toEqual({
    url: '/api/v3/materials/a/media/image',
    cache: 'no-store',
    authorization: 'Bearer transport-session',
    signal: true,
  });
  expect(result.requests[2].authorization).toBeUndefined();
  expect(result.requests[3]).toEqual({
    url: '/api/v3/tabs/tab/close',
    method: 'POST',
    keepalive: true,
    authorization: 'Bearer transport-session',
    signal: false,
  });
});

test('transport preserves error detail and diagnostic identity without retrying failed requests', async () => {
  const errors = await (async () => {
    const detail = {message: 'Подтвердите изменившийся состав', preview: {cards: 2}};
    const replies = [
      () => new Response(JSON.stringify({detail}), {status: 409, headers: {'X-Oko-Error': 'diagnostic-1'}}),
      () => new Response('{"detail":"Операция отменена"}', {status: 409, headers: {'X-Oko-Expected': '1'}}),
      () => new Response('<html>proxy failure</html>', {status: 502, headers: {'X-Oko-Error': 'diagnostic-2'}}),
      () => new Response('<html>unexpected success</html>'),
      () => {
        throw new TypeError('Network unavailable');
      },
      () => new Response('{"detail":[{"message":"invalid"}]}', {status: 422}),
    ];
    let count = 0;
    const transport = createTransport({
      token: 'session',
      origin: 'http://oko.test',
      fetch: async () => replies[count++](),
    });
    const errors: {name: string; message: string; detail?: unknown; diagnosticId?: string | null}[] = [];
    for (let i = 0; i < 6; i++) {
      try {
        await transport.json('/api/v3/action', 'POST');
      } catch (caught) {
        const error = caught as ReaderError;
        errors.push({name: error.name, message: error.message, detail: error.detail, diagnosticId: error.diagnosticId});
      }
    }
    return {errors, count};
  })();
  expect(errors.count).toBe(6);
  expect(errors.errors[0]).toEqual({
    name: 'Error',
    message: 'Connection to Oko lost',
    detail: {message: 'Подтвердите изменившийся состав', preview: {cards: 2}},
    diagnosticId: 'diagnostic-1',
  });
  expect(errors.errors[1].name).toBe('AbortError');
  expect(errors.errors[2].diagnosticId).toBe('diagnostic-2');
  expect(errors.errors[3].message).toBe('Invalid response from Oko');
  expect(errors.errors[4].message).toBe('Network unavailable');
  expect(errors.errors[5].message).toBe('Check your settings');
});

test('settings response loss prompts a read without replaying the save', async () => {
  const requests: string[] = [];
  const failures: string[] = [];
  let saved = false;
  const api = createReaderApi({
    token: 'synthetic',
    origin: 'http://oko.test',
    fetch: async (path, init) => {
      requests.push(init!.method + ' ' + path);
      if (String(path).endsWith('/status')) return Response.json({api_version: '3.0.0'});
      if (init?.method === 'PATCH') {
        saved = true;
        throw new TypeError('lost');
      }
      return Response.json({saved});
    },
    onWriteFailure: (error, lost) => {
      failures.push(String(error));
      if (lost) void api.status();
    },
  });
  await expect(
    operations.settingsPatch({client: api.client, path: {scope: 'oko', owner: 'global'}, body: {theses: true}}),
  ).rejects.toThrow('Connection to Oko lost');
  expect(requests).toEqual(['GET /api/v3/status', 'PATCH /api/v3/settings/oko/global', 'GET /api/v3/status']);
  expect(failures).toHaveLength(1);
  expect(saved).toBe(true);
});

test('server rejection stays local with its message and diagnostic identity', async () => {
  let failure: unknown, lost: boolean | undefined;
  const api = createReaderApi({
    token: 'synthetic',
    origin: 'http://oko.test',
    fetch: async (path) =>
      String(path).endsWith('/status')
        ? Response.json({api_version: '3.0.0'})
        : Response.json(
            {code: 'source_unavailable', message: 'Source is offline', details: null, diagnostic_id: 'feed-diagnostic'},
            {status: 503},
          ),
    onWriteFailure: (error, disconnected) => {
      failure = error;
      lost = disconnected;
    },
  });
  await expect(api.collect()).rejects.toThrow('Source is offline');
  expect(failure).toMatchObject({
    message: 'Source is offline',
    code: 'source_unavailable',
    diagnosticId: 'feed-diagnostic',
  });
  expect(lost).toBe(false);
});

test('independent SDK accepts compatible versions and rejects another major before mutation', async () => {
  const results = [];
  for (const version of ['3.1.0', '3.0.1', '4.0.0']) {
    const methods: string[] = [];
    const api = createReaderApi({
      token: 'synthetic',
      origin: 'http://oko.test',
      fetch: async (path, options) => {
        methods.push(options?.method || 'GET');
        return Response.json(String(path).endsWith('/status') ? {api_version: version} : {ok: true});
      },
    });
    let error = '';
    try {
      await api.stop();
    } catch (caught) {
      error = String(caught);
    }
    results.push({version, methods, error});
  }

  for (const entry of results.slice(0, 2)) {
    assert.equal(entry.error, '');
    assert.deepEqual(entry.methods, ['GET', 'POST']);
  }
  assert.deepEqual(results[2]!.methods, ['GET']);
  assert.match(results[2]!.error, /Unsupported Oko API version/);
});
