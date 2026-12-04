import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


REPO = 'pangbai520/White-Language-Release'
TAG = '0.3.8-alpha2'
SHA = '056af5f76cfea66febbc4e03b9975368140b85cd'
TARGETS = {
    'linux-armv7': (46910922793, 15642000957),
    'macos-x64': (46910922793, 15640255166),
    'linux-arm64': (46910922793, 15631090015),
    'linux-x64': (46910922793, 15626967187),
    'windows-x32': (46910922793, 15626387724),
    'windows-x64': (46910922793, 15625957139),
    'macos-arm64': (46910922793, 15625033167),
    'linux-x86': (47316261346, 15836108450),
}


def request(path):
    for attempt in range(4):
        try:
            result = subprocess.run(['gh', 'api', path], capture_output=True, timeout=45)
            if result.returncode == 0:
                return json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2 ** attempt)
    raise RuntimeError(f'Could not read GitHub metadata: {path}')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def filenames(platform):
    if platform.startswith('windows-'):
        arch = platform.split('-')[1]
        return {f'WhiteLanguage-Windows-{arch}-Setup-{TAG}.exe',
                f'WhiteLanguage-Windows-{arch}-Portable-{TAG}.zip'}
    return {f'whitelang-{platform}-{TAG}.tar.gz'}


def download(archive, artifact_id, size, expected):
    endpoint = f'repos/{REPO}/actions/artifacts/{artifact_id}/zip'
    for attempt in range(4):
        try:
            with archive.open('wb') as output:
                result = subprocess.run(['gh', 'api', endpoint], stdout=output,
                                        stderr=subprocess.PIPE, timeout=360)
            if result.returncode == 0 and archive.stat().st_size == size and digest(archive) == expected:
                return
        except subprocess.TimeoutExpired:
            pass
        # Don't log transfer stderr, it may contain the temporary signed URL.
        print(f'Artifact {artifact_id}: download or verification failed (attempt {attempt + 1})', flush=True)
        time.sleep(2 ** attempt)
    raise RuntimeError(f'Could not verify Actions archive {artifact_id}')


def take(root, platform, asset):
    run, artifact_id = TARGETS[platform]
    expected = asset['digest'].removeprefix('sha256:')
    archive = root / f'{platform}.actions.zip'
    download(archive, artifact_id, asset['size_in_bytes'], expected)
    receipt = []
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        wanted = filenames(platform)
        if len(entries) != len(wanted) or {entry.filename for entry in entries} != wanted:
            raise RuntimeError(f'{platform}: unexpected archive contents: {bundle.namelist()}')
        for entry in entries:
            target = root / 'packages' / entry.filename
            with bundle.open(entry) as source, target.open('xb') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
            if target.stat().st_size != entry.file_size or not entry.file_size:
                raise RuntimeError(f'{platform}: packaged file size mismatch: {entry.filename}')
            receipt.append({'name': target.name, 'sha256': digest(target), 'bytes': entry.file_size,
                            'run': run, 'artifact': artifact_id, 'artifact_sha256': expected})
    archive.unlink()
    print(f'{platform}: exact artifact ID, archive SHA-256 and {len(receipt)} file(s) verified', flush=True)
    return receipt


def main(root):
    (root / 'packages').mkdir(parents=True)
    inventories = {}
    for run in sorted({run for run, _ in TARGETS.values()}):
        data = request(f'repos/{REPO}/actions/runs/{run}/artifacts?per_page=100')
        inventories[run] = {asset['id']: asset for asset in data['artifacts']}
    inputs = []
    for platform, (run, artifact_id) in TARGETS.items():
        asset = inventories[run].get(artifact_id)
        if (not asset or asset['name'] != 'assets-' + platform or asset['expired']
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest') or '')):
            raise RuntimeError(f'{platform}: Actions artifact metadata does not match')
        inputs.append((platform, asset))
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [pool.submit(take, root, platform, asset) for platform, asset in inputs]
        packages = sorted([file for task in results for file in task.result()], key=lambda file: file['name'])
    wanted = set().union(*(filenames(platform) for platform in TARGETS))
    if len(packages) != 10 or {file['name'] for file in packages} != wanted:
        raise RuntimeError('Expected exactly 10 verified release files')
    pending = root / 'receipt.part'
    pending.write_text(json.dumps({'version': TAG, 'source': SHA, 'files': packages}, indent=2) + '\n',
                       encoding='utf-8')
    pending.replace(root / 'receipt.json')


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
