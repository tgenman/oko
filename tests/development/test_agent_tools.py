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
