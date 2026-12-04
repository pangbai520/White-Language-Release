import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


REPO = 'pangbai520/White-Language-Release'
RELEASE = f'repos/{REPO}/releases/466139972'
ASSETS = f'repos/{REPO}/releases/assets'
TAG = 'v0.3.8-alpha2'
SOURCE = '056af5f76cfea66febbc4e03b9975368140b85cd'
NEW = 'checked-056af5f7-'
OLD = 'old-fbd53c97-'
OLD_IDS = {822368844, 822368850, 821739485, 822368840, 822368839}
ROOT = Path(sys.argv[2]).resolve()


def gh(*args, timeout=60):
    return subprocess.run(['gh', *args], capture_output=True, timeout=timeout)


def api(path, *args, method='GET'):
    # Only reads can be retried without first checking the result on GitHub.
    for attempt in range(4 if method == 'GET' else 1):
        result = gh('api', '--method', method, path, *args)
        if result.returncode == 0:
            return json.loads(result.stdout) if result.stdout.strip() else None
        if method != 'GET' or attempt == 3:
            raise RuntimeError(result.stderr.decode(errors='replace').strip())
        time.sleep(2)


def release():
    info = api(RELEASE)
    if not info['draft'] or info['tag_name'] != TAG or info['target_commitish'] != 'main':
        raise RuntimeError('Expected the original alpha2 draft, refusing to change it')
    return {asset['name']: asset for asset in info['assets']}


def matches(asset, file):
    return (asset and asset['state'] == 'uploaded' and asset['size'] == file['bytes']
            and asset.get('digest') == 'sha256:' + file['sha256'])


def collect_receipt():
    data = json.loads((ROOT / 'receipt.json').read_text(encoding='utf-8'))
    if data['version'] != TAG[1:] or data['source'] != SOURCE or len(data['files']) != 10:
        raise RuntimeError('Unexpected release verification receipt')
    files = {file['name']: file for file in data['files']}
    if len(files) != 10 or any(Path(name).name != name for name in files):
        raise RuntimeError('Unexpected release filename in the receipt')
    return files


def assert_no_unknown(assets, files):
    for name, asset in assets.items():
        if name in files and (asset['id'] in OLD_IDS or matches(asset, files[name])):
            continue
        if name.startswith(NEW) and name[len(NEW):] in files:
            continue
        if name.startswith(OLD) and name[len(OLD):] in files and asset['id'] in OLD_IDS:
            continue
        raise RuntimeError(f'Unexpected asset in alpha2 draft: {name}, {asset["id"]}')


def upload(file, before):
    name = file['name']
    draft_name = NEW + name
    if matches(before.get(name), file) or matches(before.get(draft_name), file):
        print(f'Already verified on GitHub: {name}', flush=True)
        return
    source = ROOT / 'packages' / name
    pending = ROOT / 'upload' / draft_name
    with source.open('rb') as reader:
        if hashlib.file_digest(reader, 'sha256').hexdigest() != file['sha256']:
            raise RuntimeError(f'Local package has changed: {name}')
    if not pending.exists():
        os.link(source, pending)
    for attempt in range(4):
        print(f'Uploading {name} to the draft (attempt {attempt + 1})', flush=True)
        args = ['release', 'upload', TAG, str(pending), '--repo', REPO]
        # Only an incomplete or failed upload with our temporary name may be replaced.
        if draft_name in before:
            args.append('--clobber')
        result = gh(*args, timeout=900)
        before = release()
        if matches(before.get(draft_name), file):
            print(f'GitHub SHA-256 verified: {name}', flush=True)
            return
        error = result.stderr.decode(errors='replace').strip() or 'Remote package digest did not match'
        if attempt == 3:
            raise RuntimeError(f'{name}: {error}')
        print(f'{name}: {error}', flush=True)
        time.sleep(2)


def rename(asset, name):
    result = api(f'{ASSETS}/{asset["id"]}', '-f', 'name=' + name, method='PATCH')
    if result['name'] != name or result.get('digest') != asset.get('digest'):
        raise RuntimeError(f'Failed to verify rename: {name}')


def verify(files):
    assets = release()
    if set(assets) != set(files) or not all(matches(assets[name], file) for name, file in files.items()):
        raise RuntimeError('Final draft does not contain exactly the ten verified files')
    print('Final draft: 10/10 exact filenames, lengths and SHA-256 digests verified', flush=True)


def main():
    files = collect_receipt()
    assets = release()
    assert_no_unknown(assets, files)
    if sys.argv[1] == 'stage':
        (ROOT / 'upload').mkdir(exist_ok=True)
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = [pool.submit(upload, file, assets) for file in files.values()]
            for task in tasks:
                task.result()
        assets = release()
        if not all(matches(assets.get(name), file) or matches(assets.get(NEW + name), file)
                   for name, file in files.items()):
            raise RuntimeError('Not all ten new assets have been verified in the draft')
        print('All ten new packages are present and verified; old filenames untouched', flush=True)
    elif sys.argv[1] == 'swap':
        if not all(matches(assets.get(name), file) or matches(assets.get(NEW + name), file)
                   for name, file in files.items()):
            raise RuntimeError('Missing or mismatched staged file; do not replace anything')
        for name, file in files.items():
            old = assets.get(name)
            if matches(old, file):
                continue
            if old:
                if old['id'] not in OLD_IDS or OLD + name in assets:
                    raise RuntimeError(f'Unexpected original asset: {name}')
                rename(old, OLD + name)
            rename(assets[NEW + name], name)
            print(f'Canonical draft filename: {name}', flush=True)
        assets = release()
        assert_no_unknown(assets, files)
        if not all(matches(assets.get(name), file) for name, file in files.items()):
            raise RuntimeError('Canonical filenames not all verified; keep the archived originals')
        for name, asset in assets.items():
            if name.startswith(OLD) and asset['id'] in OLD_IDS:
                api(f'{ASSETS}/{asset["id"]}', method='DELETE')
                print(f'Removed replaced draft asset: {name[len(OLD):]}', flush=True)
        verify(files)
    elif sys.argv[1] == 'verify':
        verify(files)
    else:
        raise RuntimeError('Expected stage, swap, or verify')


if __name__ == '__main__':
    main()
