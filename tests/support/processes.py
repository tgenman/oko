from tests.support.cards import read_all_cards
import json, os, subprocess, sys, time, httpx
from pathlib import Path
from tempfile import NamedTemporaryFile


ROOT = Path(__file__).resolve().parents[2]


class ServerProcess(subprocess.Popen):
    log_path: Path

    def __init__(self, arguments, *args, **kwargs):
        if 'tests.process_server' in arguments and '--database-url-file' not in arguments:
            from tests.support.storage import database_url

            root = Path(arguments[arguments.index('--data') + 1])
            database_url(root)
            arguments = [*arguments, '--database-url-file', str(root / '.test-database-url')]
        super().__init__(arguments, *args, **kwargs)


class ProcessClock:
    """Atomic test-owned clock shared with one subprocess; real waits stay bounded."""

    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / 'process-clock'
        self.now = 100.0
        self.advance(0)

    def advance(self, seconds: float):
        self.now += seconds
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(str(self.now))
        temporary.replace(self.path)


def launch(
    root: Path,
    fault: str = '',
    lease: str = '6',
    grace: str = '15',
    *,
    model_origin: str = '',
    clock: ProcessClock | None = None,
    api_only: bool = False,
    web_media: bool = False,
    database_url_file: Path | None = None,
):
    if database_url_file is None:
        from tests.support.storage import database_url

        database_url(root)
        database_url_file = root / '.test-database-url'
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT),
        OKO_TEST_FAULT=fault,
        OKO_TEST_MODEL_ORIGIN=model_origin,
        OKO_TEST_CLOCK=str(clock.path) if clock else '',
        OKO_TEST_WEB_MEDIA='1' if web_media else '',
    )
    if database_url_file is not None:
        env.pop('OKO_TEST_POSTGRES_URL', None)
    logs = root / 'process-logs'
    logs.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=logs, prefix='server-', suffix='.log', delete=False) as output:
        process = ServerProcess(
            [
                sys.executable,
                '-m',
                'tests.process_server',
                '--data',
                str(root),
                '--no-browser',
                *([] if web_media else ['--synthetic-source']),
                '--lease',
                lease,
                '--grace',
                grace,
                *(['--api-only'] if api_only else []),
                *(['--database-url-file', str(database_url_file)] if database_url_file else []),
            ],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        process.log_path = Path(output.name)
    return process


def startup_failure(message: str, process: ServerProcess) -> AssertionError:
    with process.log_path.open('rb') as output:
        output.seek(0, os.SEEK_END)
        output.seek(max(0, output.tell() - 8192))
        tail = output.read(8192).decode('utf-8', errors='replace')
    return AssertionError(f'{message} (pid={process.pid}, exit={process.poll()})\nLog: {process.log_path}\n{tail}')


def connect(root: Path, process):
    for _ in range(250):
        try:
            metadata = json.loads((root / 'runtime.json').read_text())
            with httpx.Client(
                base_url=metadata['url'], headers={'Authorization': 'Bearer ' + metadata['token']}, timeout=2
            ) as client:
                client.get('/api/v3/status').raise_for_status()
            return httpx.Client(
                base_url=metadata['url'], headers={'Authorization': 'Bearer ' + metadata['token']}, timeout=10
            )
        except (OSError, ValueError, httpx.HTTPError):
            if process.poll() is not None:
                raise startup_failure('server exited before readiness', process)
            time.sleep(0.02)
    raise startup_failure('server not ready', process)


def wait_cards(client, count):
    for _ in range(250):
        cards = read_all_cards(client, '/api/v3/cards')
        if len(cards) == count and all(not c['loading'] for c in cards):
            return cards
        time.sleep(0.02)
    raise AssertionError(cards)


def cleanup(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)
