import {createClient} from './generated/client';
import {status as runtimeStatus, stop, collect, setPower} from './generated/sdk.gen';
import type {StatusSummary} from './generated/types.gen';
import {ReaderError, decodeJson} from './errors';
import {isBinaryOperation} from './generated/media.gen';
export {ReaderError} from './errors';

export function createReaderApi({
  fetch: adapter,
  token,
  origin,
  onError,
  onWriteFailure,
}: {
  fetch: typeof fetch;
  token: string | null;
  origin: string;
  onWriteFailure?: (error: unknown, uncertain: boolean) => void;
  onError?: (error: unknown, source: string) => void;
}) {
  const reported = new WeakSet<object>();
  let versionCheck: Promise<StatusSummary> | undefined;
  async function compatible(): Promise<StatusSummary> {
    if (!versionCheck)
      versionCheck = runtimeStatus({client})
        .then((reply) => {
          if (reply.data.api_version.split('.')[0] !== '3') throw new ReaderError('Unsupported Oko API version');
          return reply.data;
        })
        .catch((error) => {
          versionCheck = undefined;
          throw error;
        });
    return versionCheck;
  }
  const client = createClient({
    baseUrl: origin,
    cache: 'no-store',
    throwOnError: true,
    fetch: async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      const url = new URL(request.url);
      if (url.origin !== origin) throw new ReaderError('Unexpected API address');
      const headers = new Headers(request.headers);
      if (token) headers.set('Authorization', 'Bearer ' + token);
      const body = request.body ? await request.text() : undefined;
      const write = !['GET', 'HEAD'].includes(request.method);
      try {
        if (write) await compatible();
        const response = await adapter(url.pathname + url.search, {
          method: request.method,
          headers,
          signal: request.signal,
          cache: 'no-store',
          keepalive: request.keepalive,
          ...(body === undefined ? {} : {body}),
        });
        if (
          response.status !== 304 &&
          response.status !== 204 &&
          (!response.ok || !isBinaryOperation(url.pathname, request.method))
        )
          await decodeJson(response.clone());
        return response;
      } catch (error) {
        if (
          error instanceof ReaderError &&
          error.code === 'storage_changed' &&
          url.pathname.startsWith('/api/v3/publication/')
        )
          throw error;
        if (write && url.pathname !== '/api/v3/diagnostics' && !request.signal.aborted) {
          // Only a confirmed rejection tells that the command changed nothing.
          const uncertain = !(error instanceof ReaderError && error.confirmed);
          if (!(error instanceof ReaderError))
            error = new ReaderError('Connection to Oko lost. Refreshing data…', {cause: error});
          onWriteFailure?.(error, uncertain);
        }
        if (onError && url.pathname !== '/api/v3/diagnostics') {
          if (error instanceof Error) {
            Object.assign(error, {
              materialIds: url.pathname.startsWith('/api/v3/materials/')
                ? [url.pathname.split('/')[4]]
                : url.pathname.startsWith('/api/v3/publication/')
                  ? [url.pathname.split('/')[4]]
                  : [],
            });
            reported.add(error);
          }
          onError(error, request.method + ' ' + url.pathname);
        }
        throw error;
      }
    },
  });
  client.interceptors.request.use((request, options) => {
    if (options.parseAs === 'auto' || options.parseAs === undefined)
      options.parseAs = isBinaryOperation(new URL(request.url).pathname, request.method) ? 'blob' : 'json';
    return request;
  });
  return {
    client,
    wasReported(error: unknown) {
      return typeof error === 'object' && error !== null && reported.has(error);
    },
    async status(signal?: AbortSignal): Promise<StatusSummary> {
      const reply = await runtimeStatus({client, signal});
      return reply.data;
    },
    async collect(target: import('./generated/types.gen').CollectionTarget = {scope: 'all'}) {
      return (await collect({client, body: target})).data;
    },
    async setPower(enabled: boolean) {
      return (await setPower({client, body: {enabled}})).data;
    },
    async stop() {
      return (await stop({client})).data;
    },
  };
}

export type ReaderApi = ReturnType<typeof createReaderApi>;
