import {AdminShell} from './admin/shell';
export function ReaderShell() {
  return (
    <>
      <aside id="status-panel" aria-labelledby="status-title" hidden>
        <div className="status-heading">
          <button id="status-journal-back" type="button" hidden>
            {'Back'}
          </button>
          <h2 id="status-title">{'Oko Status'}</h2>
          <button id="status-close" type="button">
            {'Done'}
          </button>
        </div>
        <p id="status-summary" role="status"></p>
        <div id="status-connection" hidden></div>
        <div id="status-body"></div>
        <div id="status-journal" hidden>
          <aside id="debug-panel" hidden aria-label="Diagnostics"></aside>
        </div>
      </aside>
      <div id="reader-shell">
        <header>
          <div className="reader-toolbar-scroll">
            <div className="reader-toolbar">
              <strong className="brand">
                <span className="brand-icon" aria-hidden="true">
                  {'👁️'}
                </span>
                {'Oko'}
              </strong>
              <div className="reader-action-group">
                <button id="add-open" type="button">
                  <span className="reader-action-icon" aria-hidden="true">
                    <svg
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.7"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    >
                      <path d="M12 5v14M5 12h14"></path>
                    </svg>
                  </span>
                  {'Add Feed'}
                </button>
              </div>
              <div className="reader-header-actions">
                <div className="reader-action-group">
                  <button id="feeds-open" type="button">
                    <span className="reader-action-icon" aria-hidden="true">
                      <svg
                        viewBox="0 0 24 24"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="1.7"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      >
                        <path d="M3 7h7l2 2h9v10H3ZM3 7V5h7l2 2h8v2"></path>
                      </svg>
                    </span>
                    {'Feeds and Folders'}
                  </button>
                  <button id="settings-open" type="button">
                    <span className="reader-action-icon" aria-hidden="true">
                      <svg
                        viewBox="0 0 24 24"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="1.7"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      >
                        <path d="m9 3 1 3h4l1-3 3 2-1 3 2 3 3 1v3l-3 1-2 3 1 2-3 1-1-3h-4l-1 3-3-2 1-3-2-3-3-1v-3l3-1 2-3-1-2Z"></path>
                        <circle cx="12" cy="12" r="3"></circle>
                      </svg>
                    </span>
                    {'Settings'}
                  </button>
                </div>
                <a id="reader-problems" href="/admin?problems=1" aria-label="Oko problems" hidden />
                <details id="app-menu">
                  <summary>Menu</summary>
                  <a href="/admin" id="admin-link">
                    Admin
                  </a>
                </details>
                <a id="reader-link" href="/" hidden>
                  ← Back to reading
                </a>
              </div>
            </div>
          </div>
        </header>
        <AdminShell />
        <main id="reading-page">
          <nav id="reading-nav" aria-label="Folders and Feeds"></nav>
          <div
            id="sidebar-resize"
            role="separator"
            aria-label="Feed List Width"
            aria-orientation="vertical"
            aria-valuemin={220}
            aria-valuemax={480}
            tabIndex={0}
          ></div>
          <section id="material-list" aria-label="Cards"></section>
          <div
            id="list-resize"
            role="separator"
            aria-label="Item List Width"
            aria-orientation="vertical"
            aria-valuemin={320}
            aria-valuemax={640}
            tabIndex={0}
          ></div>
          <article aria-label="Item">
            <div id="material"></div>
          </article>
        </main>
      </div>
      <dialog id="completion-dialog" aria-labelledby="completion-heading"></dialog>
      <dialog id="add-dialog" aria-labelledby="add-heading"></dialog>
      <dialog className="ios-settings" id="feeds-dialog" aria-labelledby="feeds-heading">
        <div className="dialog-header">
          <h1 id="feeds-heading">{'Feeds and Folders'}</h1>
          <button id="feeds-close">{'Close'}</button>
        </div>
        <div id="feeds-layout"></div>
      </dialog>
      <dialog className="ios-settings" id="settings-dialog" aria-labelledby="settings-heading">
        <div className="dialog-header">
          <h1 id="settings-heading">{'Oko Settings'}</h1>
          <button id="settings-close">{'Close'}</button>
        </div>
        <div id="global-settings"></div>
        <div data-settings-page="home">
          <h2 className="settings-group-title">{'Connections'}</h2>
          <div className="settings-group">
            <button className="settings-link" data-settings-target="models" aria-label="Models">
              <span className="settings-icon gray">{'▣'}</span>
              <span>{'Models'}</span>
              <span className="settings-value">{'Codex, llama.cpp'}</span>
              <span aria-hidden="true">{'›'}</span>
            </button>
            <button
              className="settings-link"
              data-settings-target="youtube"
              aria-label="YouTube Subtitles"
              aria-describedby="youtube-short-status"
            >
              <span className="settings-icon red">{'▶'}</span>
              <span>{'YouTube Subtitles'}</span>
              <span className="settings-value" id="youtube-short-status"></span>
              <span aria-hidden="true">{'›'}</span>
            </button>
          </div>
        </div>
        <div data-settings-page="youtube" hidden></div>
      </dialog>
    </>
  );
}
