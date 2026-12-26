"""CI status is bound to the requested Git revision."""

from pathlib import Path
import runpy

ROOT = Path(__file__).resolve().parents[2]
CI = runpy.run_path(str(ROOT / 'scripts/ci-status'))


def test_ci_uses_latest_exact_sha_and_does_not_confuse_other_runs():
    class Client:
        def pages(self, path, key):
            if key == 'workflow_runs':
                return [
                    dict(id=1, head_sha='a' * 40, name='Checks', status='completed', conclusion='success'),
                    dict(id=2, head_sha='a' * 40, name='Checks', status='in_progress', conclusion=None),
                    dict(id=3, head_sha='b' * 40, name='Checks', status='completed', conclusion='failure'),
                ]
            assert '/2/jobs?' in path
            return [dict(name='Python', status='in_progress', conclusion=None)]

    assert CI['status'](Client(), 'owner/repo', 'a' * 40, 'Checks') == dict(
        state='pending', run=2, jobs=[dict(name='Python', status='in_progress', conclusion=None)]
    )


def test_reuse_requires_latest_success_and_actual_merge_tree(monkeypatch):
    repo = 'owner/repo'
    origin = dict(full_name=repo)
    pr = dict(
        number=7, merged_at='today', merge_commit_sha='main', head=dict(repo=origin, sha='head'), base=dict(ref='main')
    )
    run = dict(
        id=42,
        run_number=2,
        run_attempt=3,
        path='.github/workflows/check.yml',
        name='Checks',
        event='pull_request',
        head_sha='head',
        repository=origin,
        head_repository=origin,
        status='completed',
        conclusion='success',
    )
    job = dict(name='Full checks', conclusion='success')
    artifact = dict(name='ci-coverage-audit-3-tree', expired=False)
    responses = {
        'commits/main/pulls?per_page=100': [pr],
        'git/commits/head': dict(tree=dict(sha='tree')),
        'actions/workflows/check.yml/runs?event=pull_request&head_sha=head&per_page=100': dict(
            total_count=2, workflow_runs=[run, dict(run, id=41, run_number=1)]
        ),
        'actions/runs/42/attempts/3/jobs?per_page=100': dict(total_count=1, jobs=[job]),
        'actions/runs/42/artifacts?name=ci-coverage-audit-3-tree': dict(total_count=1, artifacts=[artifact]),
    }

    def api(path):
        return responses[path.removeprefix('repos/owner/repo/')]

    reuse = runpy.run_path(str(ROOT / 'scripts/ci_reuse.py'))['confirmed_run']
    assert reuse(repo, 'main', 'tree', api) == 'PR #7 https://github.com/owner/repo/actions/runs/42/attempts/3'
    for record, key, value in [
        (pr['head'], 'repo', dict(full_name='fork/repo')),
        (responses['git/commits/head']['tree'], 'sha', 'other'),
        (run, 'conclusion', 'failure'),
        (run, 'event', 'push'),
        (run, 'path', '.github/workflows/other.yml'),
        (job, 'conclusion', 'skipped'),
        (artifact, 'name', 'ci-coverage-audit-3-other'),
        (responses, 'commits/main/pulls?per_page=100', [pr, dict(pr, number=8)]),
        (responses, 'commits/main/pulls?per_page=100', []),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(record, key, value)
            assert reuse(repo, 'main', 'tree', api) is None

    def offline(path):
        raise TimeoutError

    assert reuse(repo, 'main', 'tree', offline) is None
    assert reuse(repo, 'main', 'tree', lambda path: {}) is None
