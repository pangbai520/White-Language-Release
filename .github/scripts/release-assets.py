"""Bind platform archives to their White source before any release upload."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess


spec = importlib.util.spec_from_file_location('bootstrap_plan', Path(__file__).with_name('bootstrap-plan.py'))
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)

MANIFEST = 'release-assets.json'   # Actions artifact only, outside the archives
INDEX = 'white-draft-assets.json'  # Removed before publishing
WORKFLOW = '.github/workflows/release.yml'


def gh(*args):
    return subprocess.run(['gh', *args], check=True, stdout=subprocess.PIPE).stdout


def expected_names(platform, tag):
    portable = plan.ASSETS[platform].replace('*', tag[1:])
    names = {portable}
    if platform.startswith('windows-'):
        names.add(portable.replace('-Portable-', '-Setup-', 1).removesuffix('.zip') + '.exe')
    return names


def fingerprint(path):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f'Invalid release file: {path}')
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return dict(size=path.stat().st_size, digest='sha256:' + digest)


def identity(tag, commit, platform, run_id, operation):
    if not plan.VERSION.fullmatch(tag) or not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('Invalid release tag or source commit')
    if platform not in plan.ASSETS or not re.fullmatch('[1-9][0-9]*', run_id):
        raise ValueError('Invalid platform or workflow run ID')
    if operation not in ('push', 'repair', 'validate'):
        raise ValueError('Unknown build operation')
    return dict(schema=1, version=tag, commit=commit, platform=platform,
                run_id=run_id, operation=operation)


def describe(directory, tag, commit, platform, run_id, operation, *, recording=False):
    metadata = identity(tag, commit, platform, run_id, operation)
    names = expected_names(platform, tag)
    expected = names if recording else names | {MANIFEST}
    if directory.is_symlink() or {p.name for p in directory.iterdir()} != expected:
        raise ValueError(f'Missing or unexpected release files for {platform}')
    metadata['files'] = {name: fingerprint(directory / name) for name in sorted(names)}
    return metadata


def read_artifacts(root, tag, commit, run_id, operation):
    if operation not in ('push', 'repair'):
        raise ValueError('Only a release or repair run can supply release assets')
    result = {}
    if not root.exists():
        return result
    if root.is_symlink() or not root.is_dir():
        raise ValueError('Invalid release artifact directory')
    for directory in root.iterdir():
        platform = directory.name.removeprefix('assets-')
        if directory.name != 'assets-' + platform or platform not in plan.ASSETS:
            raise ValueError(f'Unexpected release artifact: {directory.name}')
        manifest = directory / MANIFEST
        if directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            raise ValueError(f'Missing release manifest for {platform}')
        metadata = json.loads(manifest.read_bytes())
        if metadata != describe(directory, tag, commit, platform, run_id, operation):
            raise ValueError(f'Release identity or file digest mismatch for {platform}')
        result[platform] = metadata
    return result


def release_run(repository, tag, requested, current):
    """Trust the original Release tag push, or an explicit repair on main.

    The Release tag SHA describes the builder, never the White source SHA.
    Dispatched runs additionally require a repair manifest before snapshot recovery.
    """
    api = f'repos/{repository}'
    if requested:
        if not re.fullmatch('[1-9][0-9]*', requested) or requested == current:
            raise ValueError('Invalid source_run_id')
        run = json.loads(gh('api', f'{api}/actions/runs/{requested}'))
    else:
        runs = json.loads(gh('api', f'{api}/actions/workflows/release.yml/runs?event=push&per_page=100'))
        run = next((r for r in runs['workflow_runs'] if r['head_branch'] == tag
                    and r['status'] == 'completed' and str(r['id']) != current), None)
        if run is None:
            return None
    run_id = str(run['id'])
    if ((requested and requested != run_id) or run['status'] != 'completed'
            or run['path'] != WORKFLOW or run['repository']['full_name'] != repository
            or run['head_repository']['full_name'] != repository):
        raise ValueError('Untrusted source workflow run')
    if requested and run['event'] == 'workflow_dispatch' and run['head_branch'] == 'main':
        return run_id, 'repair'
    if run['event'] != 'push' or run['head_branch'] != tag:
        raise ValueError('Recovery requires a release tag push or a main branch repair')
    builder = json.loads(gh('api', f'{api}/commits/{tag}'))['sha']
    if run['head_sha'] != builder:
        raise ValueError('Source run does not match the Release tag commit')
    return run_id, 'push'


def draft(repository, tag):
    # Listing includes private drafts. An API failure must not look like absence.
    pages = json.loads(gh('api', '--paginate', '--slurp', f'repos/{repository}/releases?per_page=100'))
    matches = [r for page in pages for r in page if r['tag_name'] == tag]
    if not matches:
        return None
    if len(matches) != 1 or matches[0]['draft'] is not True:
        raise ValueError(f'Refusing to change an already published or ambiguous release: {tag}')
    return matches[0]


def inventory(bundles):
    return {name: info for bundle in bundles.values() for name, info in bundle['files'].items()}


def check_remote(release, expected):
    assets = release['assets']
    actual = {a['name']: dict(size=a['size'], digest=a.get('digest')) for a in assets}
    if len(actual) != len(assets) or actual != expected:
        raise ValueError('Draft names, sizes or SHA-256 digests differ from the verified assets')


def validate_index(raw, tag, commit):
    bundles = json.loads(raw)
    for platform, bundle in bundles.items():
        operation = bundle['operation']
        expected = identity(tag, commit, platform, bundle['run_id'], operation)
        if (operation == 'validate' or any(bundle.get(k) != v for k, v in expected.items())
                or set(bundle['files']) != expected_names(platform, tag)):
            raise ValueError(f'Invalid draft identity for {platform}')
        for info in bundle['files'].values():
            if info['size'] <= 0 or not re.fullmatch('sha256:[0-9a-f]{64}', info.get('digest') or ''):
                raise ValueError('Missing draft asset size or digest')
    return bundles


def previous_bundles(repository, release, tag, commit):
    if not release or not release['assets']:
        return {}
    index = next((a for a in release['assets'] if a['name'] == INDEX), None)
    if index is None:
        raise ValueError('Unverified draft assets require a full set of checked replacements')
    if not 0 < index['size'] <= 65536:
        raise ValueError('Invalid draft index size')
    raw = gh('api', f"repos/{repository}/releases/assets/{index['id']}", '-H', 'Accept: application/octet-stream')
    proof = dict(size=len(raw), digest='sha256:' + hashlib.sha256(raw).hexdigest())
    if proof['digest'] != index.get('digest') or proof['size'] != index['size']:
        raise ValueError('Invalid draft index digest')
    bundles = validate_index(raw, tag, commit)
    check_remote(release, {**inventory(bundles), INDEX: proof})
    return bundles


def combine(tag, platform, current, recovered, previous):
    """Current builds replace their target. Recovery only fills holes."""
    if platform == 'all':
        if recovered:
            raise ValueError('Only single-platform repairs can recover assets')
    else:
        if platform == 'linux-armv7':
            # The x64 build is only the cross-compiler host for this repair.
            current = {p: b for p, b in current.items() if p != 'linux-x64'}
        if set(current) - {platform}:
            raise ValueError('Unexpected platform in the current repair')
    bundles = dict(previous)
    uploads = []
    for root, builds in (('recovered_assets', recovered), ('current_assets', current)):
        for name, bundle in builds.items():
            if root == 'recovered_assets' and (name in bundles or name == platform):
                continue
            bundles[name] = bundle
            uploads.extend(Path(root, 'assets-' + name, f) for f in sorted(expected_names(name, tag)))
    # A stale draft can never substitute for a missing build in this run.
    required = set(plan.ASSETS) if platform == 'all' else {platform}
    return bundles, uploads, required <= set(current)


def checked_draft(repository, tag, release_id, expected):
    release = json.loads(gh('api', f'repos/{repository}/releases/{release_id}'))
    if release['tag_name'] != tag or release['draft'] is not True or release['id'] != release_id:
        raise ValueError('The draft changed while staging release assets')
    check_remote(release, expected)
    return release


def check_recovered_bootstraps(repository, source, recovered, platforms):
    # Packaging and the native suite run independently. A failed run can
    # still have complete archives for hosts that failed their own tests.
    required = set(recovered).intersection(platforms)
    if not required:
        return
    pages = json.loads(gh('api', '--paginate', '--slurp',
                          f'repos/{repository}/actions/runs/{source}/jobs?filter=latest&per_page=100'))
    passed = {job['name'] for page in pages for job in page['jobs'] if job['conclusion'] == 'success'}
    for name in sorted(required):
        if f'White bootstrap and tests on {name}' not in passed:
            print(f'::warning::Skipping {name} from run {source} without a successful White bootstrap.')
            del recovered[name]


def stage(repository, tag, commit, platform, output):
    current = read_artifacts(Path('current_assets'), tag, commit,
                             os.environ['GITHUB_RUN_ID'], os.environ['OPERATION'])
    recovered = {}
    source = os.environ.get('SOURCE_RUN_ID')
    if source:
        recovered = read_artifacts(Path('recovered_assets'), tag, commit, source, os.environ['SOURCE_OPERATION'])
        if not recovered and (os.environ.get('REQUESTED_RUN_ID') or os.environ['SOURCE_OPERATION'] == 'repair'):
            raise ValueError('No verified release artifacts in the requested run')
        check_recovered_bootstraps(repository, source, recovered, json.loads(os.environ['NATIVE_PLATFORMS']))

    release = draft(repository, tag)
    if release and set(current) == set(plan.ASSETS) and platform == 'all':
        # A complete rebuild can replace a legacy draft without trusting its contents.
        if {a['name'] for a in release['assets']} - set(inventory(current)) - {INDEX}:
            raise ValueError('Unexpected assets in the draft')
        previous = {}
    else:
        previous = previous_bundles(repository, release, tag, commit)
    bundles, uploads, fresh = combine(tag, platform, current, recovered, previous)
    if not uploads:
        print('::warning::No new verified release assets were produced.')
        return

    index = Path(INDEX)
    index.write_text(json.dumps(bundles, sort_keys=True) + '\n', encoding='utf-8')
    if not release:
        gh('release', 'create', tag, '-R', repository, '--draft', '--prerelease=' + os.environ['PRERELEASE'],
           '--latest=false', '--title', 'White Language ' + tag[1:])
        release = draft(repository, tag)
        if not release or release['assets']:
            raise ValueError('Expected an empty new draft')
    gh('release', 'upload', tag, '-R', repository, *map(str, uploads), str(index), '--clobber')
    checked_draft(repository, tag, release['id'], {**inventory(bundles), INDEX: fingerprint(index)})
    expected = sum(len(expected_names(p, tag)) for p in plan.ASSETS)
    print(f"release_id={release['id']}", file=output)
    print(f'missing={expected - len(inventory(bundles))}', file=output)
    print(f'fresh={str(fresh).lower()}', file=output)


def finalize(repository, tag, commit, release_id):
    # Re-read GitHub after staging and again after removing private draft metadata.
    index = Path(INDEX)
    bundles = validate_index(index.read_bytes(), tag, commit)
    if set(bundles) != set(plan.ASSETS):
        raise ValueError('Cannot publish an incomplete draft')
    expected = inventory(bundles)
    release = checked_draft(repository, tag, release_id, {**expected, INDEX: fingerprint(index)})
    asset = next(a for a in release['assets'] if a['name'] == INDEX)
    gh('api', '--method', 'DELETE', f"repos/{repository}/releases/assets/{asset['id']}")
    checked_draft(repository, tag, release_id, expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('record', 'locate', 'stage', 'finalize'))
    args = parser.parse_args()
    env = os.environ
    tag, commit, platform = env['TARGET_REF'], env['TARGET_COMMIT'], env['PLATFORM']
    repository, run = env['GITHUB_REPOSITORY'], env['GITHUB_RUN_ID']
    if not plan.VERSION.fullmatch(tag) or not re.fullmatch('[0-9a-f]{40}', commit):
        parser.error('Invalid release tag or source commit')
    if args.action == 'record':
        if plan.commit('source_repo', 'HEAD') != commit:
            raise ValueError('Unexpected White checkout before recording assets')
        directory = Path('Output')
        bundle = describe(directory, tag, commit, platform, run, env['OPERATION'], recording=True)
        (directory / MANIFEST).write_text(json.dumps(bundle, indent=2) + '\n', encoding='utf-8')
    elif args.action == 'finalize':
        finalize(repository, tag, commit, int(env['RELEASE_ID']))
    else:
        with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            if args.action == 'locate':
                # Later repairs already have the verified packages in the draft.
                # Never replay an old tag build over them by default.
                release = draft(repository, tag)
                if (not env['REQUESTED_RUN_ID'] and release
                        and any(a['name'] == INDEX for a in release['assets'])):
                    return
                result = release_run(repository, tag, env['REQUESTED_RUN_ID'], run)
                if result:
                    print('run_id=' + result[0], file=output)
                    print('operation=' + result[1], file=output)
            else:
                stage(repository, tag, commit, platform, output)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        raise SystemExit('::error::' + str(error))
