"""Look for a complete PR check of the exact tree pushed to main."""

import json
import os
import subprocess


def get(path):
    return json.loads(subprocess.check_output(['gh', 'api', path], timeout=10))


def confirmed_run(repo, sha, tree, api=get):
    try:
        return lookup(repo, sha, tree, api)
    except (OSError, subprocess.SubprocessError, LookupError, TypeError, ValueError) as error:
        print(f'Cannot confirm PR checks ({type(error).__name__}), running all checks')


def lookup(repo, sha, tree, api):
    root = f'repos/{repo}'
    pulls = api(f'{root}/commits/{sha}/pulls?per_page=100')
    merged = [pr for pr in pulls if pr['merged_at']]
    if len(pulls) >= 100 or len(merged) != 1:
        return
    pr = merged[0]
    if pr['merge_commit_sha'] != sha or pr['base']['ref'] != 'main' or pr['head']['repo']['full_name'] != repo:
        return
    head = pr['head']['sha']
    if api(f'{root}/git/commits/{head}')['tree']['sha'] != tree:
        return

    actions = f'{root}/actions'
    data = api(f'{actions}/workflows/check.yml/runs?event=pull_request&head_sha={head}&per_page=100')
    if data['total_count'] != len(data['workflow_runs']):
        return
    run = max(data['workflow_runs'], key=lambda row: row['run_number'], default=None)
    if (
        not run
        or run['path'] != '.github/workflows/check.yml'
        or run['name'] != 'Checks'
        or run['event'] != 'pull_request'
        or run['head_sha'] != head
        or run['head_repository']['full_name'] != repo
        or run['repository']['full_name'] != repo
        or run['status'] != 'completed'
        or run['conclusion'] != 'success'
    ):
        return

    path = f'{actions}/runs/{run["id"]}'
    attempt = run['run_attempt']
    jobs = api(f'{path}/attempts/{attempt}/jobs?per_page=100')
    full = [job for job in jobs['jobs'] if job['name'] == 'Full checks']
    if jobs['total_count'] != len(jobs['jobs']) or len(full) != 1 or full[0]['conclusion'] != 'success':
        return
    name = f'ci-coverage-audit-{attempt}-{tree}'
    audit = api(f'{path}/artifacts?name={name}')
    if audit['total_count'] == 1:
        (artifact,) = audit['artifacts']
        if artifact['name'] == name and artifact['expired'] is False:
            return f'PR #{pr["number"]} https://github.com/{repo}/actions/runs/{run["id"]}/attempts/{attempt}'


if __name__ == '__main__':
    tree = subprocess.check_output(['git', 'rev-parse', 'HEAD^{tree}'], text=True).strip()
    proof = confirmed_run(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_SHA'], tree)
    if proof:
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print(f'proof={proof}', file=output)
    else:
        print('No matching successful PR checks, running all checks')
