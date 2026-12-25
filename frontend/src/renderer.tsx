import {Component, type ErrorInfo, type ReactNode} from 'react';
import {createPortal, flushSync} from 'react-dom';
import {createRoot, type Root} from 'react-dom/client';

let root: Root | undefined;
let shell: ReactNode = null;
let disposed = false;
const surfaces = new Map<HTMLElement, ReactNode>();
const portalKeys = new WeakMap<HTMLElement, string>();
let surfaceSequence = 0;
let reportRenderError: (error: Error, source: string) => void = () => {};

class SurfaceBoundary extends Component<{children: ReactNode; name: string}, {failed: boolean}> {
  state = {failed: false};
  static getDerivedStateFromError() {
    return {failed: true};
  }
  componentDidCatch(error: Error, _info: ErrorInfo) {
    const source = 'Rendering interface: ' + this.props.name;
    queueMicrotask(() => reportRenderError(error, source));
  }
  render() {
    return this.state.failed ? (
      <p role="alert">Could not display Oko. See diagnostics for details.</p>
    ) : (
      this.props.children
    );
  }
}

function render() {
  if (disposed) return;
  if (!root) {
    const host = document.getElementById('react-root');
    if (!host) throw new Error('Reader React root is missing');
    root = createRoot(host);
  }
  flushSync(() =>
    root!.render(
      <>
        {shell}
        {[...surfaces].map(([host, node]) =>
          createPortal(
            <SurfaceBoundary name={host.id || host.parentElement?.id || 'Interface section'}>{node}</SurfaceBoundary>,
            host,
            portalKeys.get(host),
          ),
        )}
      </>,
    ),
  );
}

// Composition only: each surface keeps its own React state and resources.
// The shell and all named surfaces share this one React tree.
export function mountSurface(host: HTMLElement, node: ReactNode) {
  if (disposed) return () => {};
  // Claim the shell slot once; portals do not clear its initial placeholder.
  if (!surfaces.has(host)) {
    host.replaceChildren();
    if (!portalKeys.has(host)) portalKeys.set(host, 'surface-' + ++surfaceSequence);
  }
  surfaces.set(host, node);
  render();
  return () => {
    surfaces.delete(host);
    render();
  };
}

export function initializeReaderShell(node: ReactNode) {
  shell = node;
  render();
}
export function setRenderReporter(reporter: typeof reportRenderError) {
  reportRenderError = reporter;
}

// End the document lifetime before its DOM is removed, including effect observers.
export function disposeReaderShell() {
  disposed = true;
  root?.unmount();
  root = undefined;
  shell = null;
  surfaces.clear();
}
