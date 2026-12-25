"""The installed backup command preserves an offline library and successful history."""

import json
import os
from pathlib import Path
import subprocess
import pytest
import sys

ROOT = Path(__file__).resolve().parents[2]


def test_check_rejects_public_credentials_without_disclosing_contents(tmp_path):
    backup = tmp_path / 'backup'
    backup.mkdir()
    password = tmp_path / 'password'
    password.write_text('private-backup-canary')
    password.chmod(0o644)
    credentials = tmp_path / 'credentials'
    credentials.write_text('AWS_ACCESS_KEY_ID=synthetic\nAWS_SECRET_ACCESS_KEY=private-s3-canary\n')
    credentials.chmod(0o600)
    (backup / 'config.json').write_text(
        json.dumps(
            dict(
                repository='s3:https://example.invalid/bucket/oko',
                password_file=str(password),
                credentials_file=str(credentials),
            )
        )
    )
    result = subprocess.run(
        [sys.executable, str(ROOT / 'deployment/backup.py'), '--root', str(tmp_path), 'check'],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert 'private regular file' in result.stderr
    assert 'private-backup-canary' not in result.stdout + result.stderr
    assert 'private-s3-canary' not in result.stdout + result.stderr


def installation(tmp_path):
    root = tmp_path / 'installation'
    (root / 'backup').mkdir(parents=True)
    (root / 'data/media').mkdir(parents=True)
    (root / 'data/media/image.bin').write_bytes(b'synthetic-media')
    (root / 'secrets').mkdir()
    (root / 'secrets/database-reader').write_text('synthetic-private-dsn')
    (root / 'secrets/docker').mkdir()
    (root / 'secrets/docker/config.json').write_text('registry-token-do-not-copy')
    (root / 'release.json').write_text(
        json.dumps(dict(sha='a' * 40, image='synthetic-image', schema=dict(minimum=131, maximum=131)))
    )
    (root / 'operator').mkdir()
    (root / 'operator/compose.app.yaml').write_text('synthetic-compose')
    for name, value in [
        ('password', 'private-backup-canary'),
        ('credentials', 'AWS_ACCESS_KEY_ID=synthetic\nAWS_SECRET_ACCESS_KEY=private-s3-canary\n'),
    ]:
        path = root / name
        path.write_text(value)
        path.chmod(0o600)
    (root / 'backup/config.json').write_text(
        json.dumps(
            dict(
                repository=str(tmp_path / 'repository'),
                password_file=str(root / 'password'),
                credentials_file=str(root / 'credentials'),
            )
        )
    )
    tools = tmp_path / 'bin'
    tools.mkdir()
    source = tools / 'external.py'
    source.write_text("""#!/usr/bin/env python3
import json,os,pathlib,shutil,sys,time
root=pathlib.Path(os.environ['SYNTHETIC_ROOT']); args=sys.argv[1:]; name=pathlib.Path(sys.argv[0]).name
state=root/'running'; running=not state.exists() or state.read_text()=='yes'
with (root/'events').open('a') as f:f.write(name+' '+ ' '.join(args)+'\\n')
if name=='docker':
 if args[0]=='inspect':
  if '--format' in args:print('true' if running else 'false')
  else:print(json.dumps([{'Config':{'Labels':{'org.oko.restore.root':os.environ.get('RESTORE_TARGET','')}},'State':{'Running':True}}]))
 elif 'psql' in args:
  if '-Atc' in args:print('0')
  else:(root/'restore-work-disabled.sql').write_bytes(sys.stdin.buffer.read())
 elif 'stop' in args:state.write_text('no')
 elif 'up' in args:state.write_text('yes')
 elif 'pg_dump' in args:
  if os.environ.get('PAUSE_DUMP'):
   (root/'paused').write_text('yes');time.sleep(60)
  sys.stdout.buffer.write(b'PGDMP-synthetic')
elif name=='systemctl':
 if args[0]=='start' and os.environ.get('FAIL_HELPER_START'):sys.exit(1)
 if args[0]=='is-active':sys.exit(0 if running else 3)
elif name=='restic':
 (root/'observed-cache').write_text(os.environ.get('RESTIC_CACHE_DIR',''))
 repo=pathlib.Path(os.environ['RESTIC_REPOSITORY']);repo.mkdir(exist_ok=True)
 if args[0]=='backup':
  if os.environ.get('FAIL_UPLOAD'):sys.exit(2)
  shutil.copytree(pathlib.Path.cwd()/'snapshot',repo/'snapshot',dirs_exist_ok=True)
  print(json.dumps({'message_type':'summary','snapshot_id':'b'*64}))
 elif args[0]=='restore':
  if os.environ.get('FAIL_RESTORE'):sys.exit(1)
  if args[1]=='b'*64 and (repo/'retagged').exists():sys.exit(10)
  target=pathlib.Path(args[args.index('--target')+1]);shutil.copytree(repo/'snapshot',target/'snapshot')
  if os.environ.get('CORRUPT_RESTORE'):(target/'snapshot/data/media/image.bin').write_bytes(b'corrupt')
 elif args[0]=='tag':
  (repo/'retagged').write_text('yes')
  print(json.dumps({'message_type':'changed','old_snapshot_id':'b'*64,'new_snapshot_id':'c'*64}))
  print(json.dumps({'message_type':'summary','changed_snapshots':1}))
 elif args[0]=='check' and os.environ.get('FAIL_CHECK'):sys.exit(1)
""")
    source.chmod(0o755)
    for name in ('docker', 'systemctl', 'restic'):
        (tools / name).symlink_to(source)
    environment = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'], SYNTHETIC_ROOT=str(root))
    return root, environment


def run_backup(root, environment, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / 'deployment/backup.py'), '--root', str(root), *args],
        capture_output=True,
        text=True,
        env=environment,
    )


def test_backup_resumes_before_upload_and_excludes_registry(tmp_path):
    root, env = installation(tmp_path)
    result = run_backup(root, env, 'backup', '--kind', 'nightly')
    assert result.returncode == 0, result.stderr
    status = json.loads((root / 'backup/status.json').read_text())
    assert status['last_attempt_result'] == 'success'
    assert status['last_success_timestamp_seconds'] > 0
    assert status['last_success_size_bytes'] > 0
    events = (root / 'events').read_text().splitlines()
    assert next(i for i, line in enumerate(events) if ' up ' in line) < next(
        i for i, line in enumerate(events) if line.startswith('restic backup')
    )
    saved = tmp_path / 'repository/snapshot'
    assert (saved / 'data/media/image.bin').read_bytes() == b'synthetic-media'
    assert not (saved / 'secrets/docker').exists()
    assert not (saved / 'password').exists()
    assert (saved / 'checksums.json').is_file()
    assert 'verified' in next(line for line in events if line.startswith('restic tag'))
    assert 'restic forget' in '\n'.join(events)


def test_backup_does_not_download_a_second_copy(tmp_path):
    root, env = installation(tmp_path)
    result = run_backup(root, env, 'backup')
    assert result.returncode == 0, result.stderr
    # Two complete copies of the library once exhausted the disk of a live reader.
    assert 'restic restore' not in (root / 'events').read_text()
    status = json.loads((root / 'backup/status.json').read_text())
    saved = tmp_path / 'repository/snapshot'
    assert status['last_success_size_bytes'] == sum(path.stat().st_size for path in saved.rglob('*') if path.is_file())


def test_insufficient_space_fails_before_stopping_services(tmp_path):
    root, env = installation(tmp_path)
    (root / 'backup/status.json').write_text(
        json.dumps(dict(last_success_timestamp_seconds=123, last_success_size_bytes=456))
    )
    # A sparse file has a huge copy size without occupying the test machine.
    with (root / 'data/media/huge.bin').open('wb') as output:
        output.truncate(8 * 1024**4)
    result = run_backup(root, env, 'backup')
    assert result.returncode != 0
    assert 'InsufficientSpace' in result.stderr
    state = json.loads((root / 'backup/status.json').read_text())
    assert state['last_attempt_result'] == 'error'
    assert state['error_class'] == 'InsufficientSpace'
    assert state['last_success_timestamp_seconds'] == 123
    events = (root / 'events').read_text() if (root / 'events').exists() else ''
    assert ' stop ' not in events and 'pg_dump' not in events and 'restic' not in events


def test_size_estimate_tolerates_files_removed_by_the_live_reader(tmp_path, monkeypatch):
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location('cloud_backup', ROOT / 'deployment/backup.py')
    backup = module_from_spec(spec)
    spec.loader.exec_module(backup)
    (tmp_path / 'kept').write_bytes(b'12345')
    scan = os.scandir

    class Vanished:
        name, path = 'gone', str(tmp_path / 'gone')

        def is_dir(self, **_):
            return False

        def stat(self, **_):
            raise FileNotFoundError(self.path)

    class Scan:
        def __init__(self, path):
            self.entries = scan(path)

        def __enter__(self):
            return iter([Vanished(), *self.entries])

        def __exit__(self, *_):
            self.entries.close()

    monkeypatch.setattr(backup.os, 'scandir', Scan)
    assert backup.tree_size(tmp_path) == 5
    monkeypatch.undo()
    assert backup.tree_size(tmp_path / 'missing') == 0


def test_failed_upload_preserves_last_success_and_never_prunes(tmp_path):
    root, env = installation(tmp_path)
    (root / 'backup/status.json').write_text(
        json.dumps(dict(last_success_timestamp_seconds=123, last_success_size_bytes=456))
    )
    result = run_backup(root, dict(env, FAIL_UPLOAD='1'), 'backup')
    assert result.returncode != 0
    state = json.loads((root / 'backup/status.json').read_text())
    assert state['last_attempt_result'] == 'error'
    assert state['last_success_timestamp_seconds'] == 123
    assert state['last_success_size_bytes'] == 456
    assert 'restic forget' not in (root / 'events').read_text()
    assert (root / 'running').read_text() == 'yes'


def test_restore_refuses_existing_target_before_remote_access(tmp_path):
    root, env = installation(tmp_path)
    target = tmp_path / 'recovery'
    target.mkdir()
    (target / 'valuable.txt').write_text('keep me')
    result = run_backup(
        root,
        env,
        'restore',
        '--snapshot',
        'b' * 64,
        '--target',
        str(target),
        '--postgres-container',
        'synthetic-recovery',
    )
    assert result.returncode != 0
    assert 'empty separate target' in result.stderr
    assert (target / 'valuable.txt').read_text() == 'keep me'
    assert not (root / 'events').exists()


@pytest.mark.parametrize('minimum', [131, 132])
def test_restore_recovers_verified_snapshot_into_dedicated_target_with_work_disabled(tmp_path, postgres_url, minimum):
    root, env = installation(tmp_path)
    release_path = root / 'release.json'
    release = json.loads(release_path.read_text())
    release['schema'] = dict(minimum=minimum, maximum=minimum)
    release_path.write_text(json.dumps(release))
    assert run_backup(root, env, 'backup').returncode == 0
    target = tmp_path / 'recovered'
    result = run_backup(
        root,
        dict(env, RESTORE_TARGET=str(target)),
        'restore',
        '--snapshot',
        json.loads((root / 'backup/status.json').read_text())['snapshot_id'],
        '--target',
        str(target),
        '--postgres-container',
        'synthetic-recovery',
    )
    assert result.returncode == 0, result.stderr
    assert (target / 'data/media/image.bin').read_bytes() == b'synthetic-media'
    assert json.loads((target / 'recovery.json').read_text())['work_enabled'] is False
    assert 'work-enabled' in (root / 'restore-work-disabled.sql').read_text()
    assert "'false'" in (root / 'restore-work-disabled.sql').read_text()
    assert (root / 'data/media/image.bin').read_bytes() == b'synthetic-media'
    # Restore operates on a dedicated database, not merely an isolated schema:
    # the emitted SQL intentionally updates every restored library in that DB.
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from uuid import uuid4
    from oko.storage.postgres_migrations import migrate
    from oko.storage.postgres_schema import MIGRATIONS

    name = 'test_restore_' + uuid4().hex
    with psycopg.connect(postgres_url, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            dsn = make_conninfo(postgres_url, dbname=name, options='')
            with psycopg.connect(dsn, autocommit=True) as restored:
                migrate(restored, MIGRATIONS)
                restored.execute("UPDATE state SET value='true' WHERE key='work-enabled'")
                restored.execute(
                    "INSERT INTO state VALUES ('storage-id',%s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                    ('"previous-timeline"',),
                )
                restored.execute("INSERT INTO folders(id,title,position) VALUES ('saved','Synthetic',42)")
                # A whole-database snapshot can include an inactive older schema.
                restored.execute('CREATE SCHEMA archived')
                restored.execute('CREATE TABLE archived.state(key text PRIMARY KEY,value text)')
                restored.execute("INSERT INTO archived.state VALUES ('work-enabled','true')")
                restored.execute('CREATE TABLE archived.reader_identity(id integer PRIMARY KEY,value text)')
                restored.execute("INSERT INTO archived.reader_identity VALUES (1,'archived-timeline')")
                restored.execute((root / 'restore-work-disabled.sql').read_text())
                identity = restored.execute(
                    "SELECT value::jsonb #>> '{}' FROM state WHERE key='storage-id'"
                ).fetchone()[0]
                assert identity != 'previous-timeline'
                assert restored.execute("SELECT position FROM folders WHERE id='saved'").fetchone()[0] == 42
                assert (
                    restored.execute("SELECT value::text FROM state WHERE key='work-enabled'").fetchone()[0] == 'false'
                )
                assert (
                    restored.execute("SELECT value FROM archived.state WHERE key='work-enabled'").fetchone()[0]
                    == 'false'
                )
                assert (
                    restored.execute('SELECT value FROM archived.reader_identity').fetchone()[0] == 'archived-timeline'
                )
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


@pytest.mark.parametrize('schema', [None, {'minimum': 130, 'maximum': 130}])
def test_restore_rejects_old_release_before_database_restore(tmp_path, schema):
    root, env = installation(tmp_path)
    release_path = root / 'release.json'
    release = json.loads(release_path.read_text())
    if schema is None:
        del release['schema']
    else:
        release['schema'] = schema
    release_path.write_text(json.dumps(release))
    assert run_backup(root, env, 'backup').returncode == 0
    target = tmp_path / 'recovered'
    result = run_backup(
        root,
        dict(env, RESTORE_TARGET=str(target)),
        'restore',
        '--snapshot',
        json.loads((root / 'backup/status.json').read_text())['snapshot_id'],
        '--target',
        str(target),
        '--postgres-container',
        'synthetic-recovery',
    )
    assert result.returncode != 0
    assert 'Backup predates the supported schema baseline' in result.stderr
    assert not target.exists()
    assert 'pg_restore' not in (root / 'events').read_text()


def test_restore_rejects_corrupt_download_before_database_restore(tmp_path):
    root, env = installation(tmp_path)
    assert run_backup(root, env, 'backup').returncode == 0
    target = tmp_path / 'recovered'
    result = run_backup(
        root,
        dict(env, RESTORE_TARGET=str(target), CORRUPT_RESTORE='1'),
        'restore',
        '--snapshot',
        json.loads((root / 'backup/status.json').read_text())['snapshot_id'],
        '--target',
        str(target),
        '--postgres-container',
        'synthetic-recovery',
    )
    assert result.returncode != 0
    assert not target.exists()
    assert 'pg_restore' not in (root / 'events').read_text()


def test_pre_migration_preserves_stopped_services_and_does_not_prune(tmp_path):
    root, env = installation(tmp_path)
    (root / 'running').write_text('no')
    result = run_backup(root, env, 'backup', '--kind', 'pre-migration')
    assert result.returncode == 0, result.stderr
    assert (root / 'running').read_text() == 'no'
    assert 'restic forget' not in (root / 'events').read_text()


def test_wrong_key_download_keeps_restore_target_absent(tmp_path):
    root, env = installation(tmp_path)
    assert run_backup(root, env, 'backup').returncode == 0
    target = tmp_path / 'not-restored'
    result = run_backup(
        root,
        dict(env, RESTORE_TARGET=str(target), FAIL_RESTORE='1'),
        'restore',
        '--snapshot',
        'b' * 64,
        '--target',
        str(target),
        '--postgres-container',
        'synthetic-recovery',
    )
    assert result.returncode != 0
    assert not target.exists()
    assert not (root / 'restore-work-disabled.sql').exists()


def test_backup_copies_required_codex_credentials_without_session_logs(tmp_path):
    root, env = installation(tmp_path)
    home = root / 'host-codex'
    (home / 'auth/sessions').mkdir(parents=True)
    (home / 'auth/auth.json').write_text('{"synthetic-login":true}')
    (home / 'auth/config.toml').write_text('synthetic=true')
    (home / 'auth/sessions/private.jsonl').write_text('private-session-do-not-copy')
    (home / 'auth/history.jsonl').write_text('private-history-do-not-copy')
    (home / 'auth/logs').mkdir()
    (home / 'auth/logs/codex.log').write_text('private-log-do-not-copy')
    (home / 'helper.json').write_text('{"synthetic":true}')
    (home / 'bridge-token').write_text('synthetic-bridge-token')
    result = run_backup(root, env, 'backup')
    assert result.returncode == 0, result.stderr
    saved = tmp_path / 'repository/snapshot/codex-host'
    assert (saved / 'auth/auth.json').read_text() == '{"synthetic-login":true}'
    assert (saved / 'auth/config.toml').read_text() == 'synthetic=true'
    assert (saved / 'helper.json').is_file()
    assert (saved / 'bridge-token').is_file()
    assert not (saved / 'auth/sessions').exists()
    assert not (saved / 'auth/history.jsonl').exists()
    assert not (saved / 'auth/logs').exists()


def test_sigkill_during_dump_can_recover_original_services_from_durable_receipt(tmp_path):
    import signal
    import time

    root, env = installation(tmp_path)
    process = subprocess.Popen(
        [sys.executable, str(ROOT / 'deployment/backup.py'), '--root', str(root), 'backup'],
        env=dict(env, PAUSE_DUMP='1'),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (root / 'paused').exists():
            assert process.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert (root / 'running').read_text() == 'no'
        assert (root / 'backup/resume.json').is_file()
        assert list((root / 'backup').glob('snapshot-*'))
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=5)
    result = run_backup(root, env, 'recover')
    assert result.returncode == 0, result.stderr
    assert (root / 'running').read_text() == 'yes'
    assert not (root / 'backup/resume.json').exists()
    assert not list((root / 'backup').glob('snapshot-*'))
