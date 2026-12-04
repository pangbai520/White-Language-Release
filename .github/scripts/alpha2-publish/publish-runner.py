import sys
import time

from stage import REPO, RELEASE, SOURCE, TAG, api, collect_receipt, gh, matches, release, verify


PREVIOUS_SOURCE = 'fbd53c976670bed55e4ac437fe322b7c9b07b8b3'
PREVIOUS_LATEST = 'v0.3.7'
SOURCE_REF = f'repos/whitelanguage/white/commits/{TAG}'


def check_latest():
    if api(f'repos/{REPO}/releases/latest')['tag_name'] != PREVIOUS_LATEST:
        raise RuntimeError('Expected v0.3.7 to remain the latest stable release')


def check_source():
    source = api(SOURCE_REF)['sha']
    if source not in (PREVIOUS_SOURCE, SOURCE):
        raise RuntimeError(f'Unexpected alpha2 source tag: {source}')
    return source


def publish():
    files = collect_receipt()
    check_latest()
    verify(files)
    for _ in range(60):
        if check_source() == SOURCE:
            break
        print('Draft verified, waiting for the maintainer to update the source tag', flush=True)
        time.sleep(15)
    else:
        raise RuntimeError('Timed out waiting for the exact alpha2 source tag; draft remains unpublished')

    # Check again immediately before making the draft public. If the draft
    # changed while the source tag was being updated, leave it unpublished.
    verify(files)
    if check_source() != SOURCE:
        raise RuntimeError('The alpha2 source tag moved, refusing to publish')
    result = gh('release', 'edit', TAG, '--repo', REPO, '--draft=false', '--prerelease', '--latest=false')
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace').strip())
    result = api(RELEASE)
    assets = {asset['name']: asset for asset in result['assets']}
    if (result['draft'] or not result['prerelease'] or result['tag_name'] != TAG
            or result['target_commitish'] != 'main' or len(result['assets']) != 10
            or set(assets) != set(files) or not all(matches(assets[name], file) for name, file in files.items())):
        raise RuntimeError('The public release does not match the verified alpha2 draft')
    check_latest()
    print(f'Published with 10 exact assets, source {SOURCE}; latest remains {PREVIOUS_LATEST}', flush=True)


if __name__ == '__main__':
    if sys.argv[1] == 'preflight':
        release()
        check_latest()
        check_source()
    elif sys.argv[1] == 'publish':
        publish()
    else:
        raise RuntimeError('Expected preflight or publish')
