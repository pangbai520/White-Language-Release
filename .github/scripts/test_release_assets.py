"""Offline tests for release artifacts, draft repairs and R2 destinations."""
from contextlib import chdir
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from test_workflows import SCRIPTS, bash_program, load


WORKFLOW = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
assets = load('release-assets')


def script(name):
    step = WORKFLOW.split('      - name: ' + name + '\n', 1)[1].split('        run: |\n', 1)[1]
    return textwrap.dedent(re.split(r'\n {0,9}\S', step, maxsplit=1)[0])


class Promotion(unittest.TestCase):
    def run_step(self, body, **env):
        bash = bash_program()
        if not bash:
            self.skipTest('Bash is unavailable')
        with tempfile.TemporaryDirectory() as root:
            return subprocess.run([bash, '-eu', '-s'], input=body, cwd=root, timeout=15,
                                  text=True, capture_output=True, env=dict(os.environ, **env))

    def sync(self, tag, flag):
        # Replace the transport before running the actual destination logic.
        return self.run_step('aws() { printf "%s\\n" "$*"; }\n' + script('Sync release assets to R2'),
                             TAG=tag, PRERELEASE=flag, R2_BUCKET='offline', R2_ENDPOINT='offline')

    def test_automatic_r2_uses_the_build_classification(self):
        for tag, destinations in (
            ('v0.3.7', ['v0.3.7', 'latest']),
            ('v0.3.8', ['v0.3.8', 'latest']),
            ('v0.3.8+local-build.2', ['v0.3.8+local-build.2', 'latest']),
            ('v0.3.8-alpha2', ['preview/v0.3.8-alpha2']),
            ('v0.3.8-rc.1', ['preview/v0.3.8-rc.1']),
        ):
            with self.subTest(tag=tag):
                selection = self.run_step(script('Select build targets') + '\ncat outputs\n',
                                          GITHUB_EVENT_NAME='push', GITHUB_REF='refs/tags/' + tag,
                                          GITHUB_REF_NAME=tag, GITHUB_OUTPUT='outputs', REQUESTED_RUN_ID='')
                self.assertEqual(selection.returncode, 0, selection.stderr)
                outputs = dict(line.split('=', 1) for line in selection.stdout.splitlines())
                result = self.sync(tag, outputs['prerelease'])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    f's3 sync all_assets/ s3://offline/{dest}/ --exclude *Portable* --delete --endpoint-url offline'
                    for dest in destinations])

    def test_unknown_prerelease_flag_never_syncs(self):
        for flag in ('', 'unknown'):
            result = self.sync('v0.3.8', flag)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('s3 sync', result.stdout)

    def test_source_run_id_is_only_for_single_repairs(self):
        for operation, platform, run in (('repair', 'all', '12'), ('validate', 'linux-x64', '12'),
                                         ('repair', 'linux-x64', '12bad')):
            result = self.run_step(script('Select build targets'), GITHUB_EVENT_NAME='workflow_dispatch',
                                   REQUESTED_OPERATION=operation, REQUESTED_PLATFORM=platform, REQUESTED_RUN_ID=run)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('source_run_id', result.stdout)

    def test_publication_requires_current_success_complete_draft_and_server_verification(self):
        body = ('gh() { echo "would publish $*"; }\n'
                'python() { echo "$*"; return "$VERIFY_STATUS"; }\n'
                + script('Verify and publish the complete release') + '\ncat outputs\n')
        good = dict(NATIVE_RESULT='success', ARMV7_RESULT='success', BUILD_ARMV7='true',
                    FRESH='true', MISSING='0', TARGET_REF=TAG, PRERELEASE='true',
                    GITHUB_REPOSITORY=REPO, GITHUB_OUTPUT='outputs', VERIFY_STATUS='0')
        for changes in (dict(NATIVE_RESULT='failure'), dict(ARMV7_RESULT='cancelled'),
                        dict(MISSING='1'), dict(FRESH='false'), dict(VERIFY_STATUS='1')):
            with self.subTest(changes=changes):
                result = self.run_step(body, **dict(good, **changes))
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('would publish', result.stdout)
        result = self.run_step(body, **good)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(result.stdout.index('release-assets.py finalize'), result.stdout.index('would publish'))
        self.assertIn('--latest=false', result.stdout)
        self.assertIn('complete=true', result.stdout)

    def test_manifests_are_recorded_after_validation_and_checked_before_snapshot_recovery(self):
        self.assertIn('python .github/scripts/test_release_assets.py -v', WORKFLOW)
        native, arm = WORKFLOW.split('  build-linux-armv7:\n', 1)
        arm, publish = arm.split('  publish-release:\n', 1)
        for build, validation in [(native, 'validate-macos-package.py'), (arm, 'ARMv7 C and White FFI hosts passed')]:
            self.assertLess(build.index(validation), build.index('release-assets.py record'))
            self.assertLess(build.index('release-assets.py record'), build.rindex('name: assets-'))
        self.assertEqual(publish.count('pattern: assets-*\n          merge-multiple: false'), 2)
        self.assertLess(publish.index('release-assets.py locate'), publish.index('path: recovered_assets'))
        self.assertLess(publish.index('release-assets.py stage'), publish.index('Recover snapshots'))
        self.assertNotIn('gh release upload', publish)


REPO = 'owner/release'
TAG = 'v0.3.8-alpha2'
COMMIT = 'a' * 40
BUILDER = 'b' * 40


class RunSelection(unittest.TestCase):
    def setUp(self):
        self.run_data = dict(id=12, repository=dict(full_name=REPO), head_repository=dict(full_name=REPO),
                             path=assets.WORKFLOW, event='push', status='completed',
                             head_sha=BUILDER, head_branch=TAG)

    def select(self, requested='12', **changes):
        run = dict(self.run_data, **changes)
        payload = run if requested else dict(workflow_runs=[run])
        with patch.object(assets, 'gh', side_effect=[json.dumps(payload), json.dumps(dict(sha=BUILDER))]):
            return assets.release_run(REPO, TAG, requested, '34')

    def test_auto_and_explicit_match_the_builder_tag_independently_of_white(self):
        for requested in ('', '12'):
            self.assertEqual(self.select(requested), ('12', 'push'))
            with self.assertRaisesRegex(ValueError, 'tag commit'):
                self.select(requested, head_sha=COMMIT)
        self.assertIsNone(self.select('', head_branch='main'))
        self.assertEqual(self.select(event='workflow_dispatch', head_branch='main'), ('12', 'repair'))

    def test_wrong_run_is_rejected(self):
        for requested in ('0', '34', '1/2', '12\n3'):
            with self.subTest(run=requested), self.assertRaises(ValueError):
                self.select(requested)
        for change in (dict(id=11), dict(status='in_progress'), dict(head_branch='v0.3.7'),
                       dict(repository=dict(full_name='other/release')),
                       dict(head_repository=dict(full_name='other/fork')),
                       dict(event='pull_request'), dict(path='.github/workflows/wir-validation.yml'),
                       dict(event='workflow_dispatch', head_branch='ci/validate')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select(**change)


class ReleaseAssets(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(chdir(temp.name))
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ID='34', OPERATION='repair',
                                     REQUESTED_RUN_ID='', SOURCE_RUN_ID='', PRERELEASE='true', NATIVE_PLATFORMS='[]'))
        self.remote = {}
        self.exists = False
        self.published = False
        self.writes = []
        self.enterContext(patch.object(assets, 'gh', side_effect=self.fake_gh))

    def fake_gh(self, *args):
        # Emulate the REST metadata from the actual uploaded bytes. No subprocess.
        files = [dict(name=name, id=i, size=len(raw), digest='sha256:' + hashlib.sha256(raw).hexdigest())
                 for i, (name, raw) in enumerate(self.remote.items(), 1)]
        release = dict(id=7, tag_name=TAG, draft=not self.published, assets=files)
        if args == ('api', '--paginate', '--slurp', f'repos/{REPO}/actions/runs/12/jobs?filter=latest&per_page=100'):
            return json.dumps(self.job_pages)
        if args[:3] == ('api', '--paginate', '--slurp'):
            return json.dumps([[release] if self.exists else []])
        if args == ('api', f'repos/{REPO}/releases/7'):
            return json.dumps(release)
        if args[:2] == ('release', 'create'):
            self.assertFalse(self.exists)
            self.assertIn('--draft', args)
            self.exists = True
        elif args[:2] == ('release', 'upload'):
            self.assertEqual(args[2:5], (TAG, '-R', REPO))
            self.assertTrue(self.exists)
            self.assertFalse(self.published)
            for path in map(Path, args[5:-1]):
                self.remote[path.name] = path.read_bytes()
        else:
            index = next(a for a in files if a['name'] == assets.INDEX)
            route = f"repos/{REPO}/releases/assets/{index['id']}"
            if args == ('api', route, '-H', 'Accept: application/octet-stream'):
                return self.remote[assets.INDEX]
            self.assertEqual(args, ('api', '--method', 'DELETE', route))
            del self.remote[assets.INDEX]
        self.writes.append(args)

    def artifact(self, platform, recovered=False, **changes):
        if recovered:
            os.environ.update(SOURCE_RUN_ID='12', SOURCE_OPERATION='push')
        root = 'recovered_assets' if recovered else 'current_assets'
        path = Path(root, 'assets-' + platform)
        path.mkdir(parents=True)
        for name in assets.expected_names(platform, TAG):
            (path / name).write_bytes((root + name).encode())
        bundle = assets.describe(path, TAG, COMMIT, platform, '12' if recovered else '34',
                                 'push' if recovered else 'repair', recording=True)
        bundle.update(changes)
        (path / assets.MANIFEST).write_text(json.dumps(bundle))
        return path

    def stage(self, platform):
        output = io.StringIO()
        assets.stage(REPO, TAG, COMMIT, platform, output)
        return dict(line.split('=', 1) for line in output.getvalue().splitlines())

    def test_record_requires_the_checked_out_white_revision(self):
        directory = Path('Output')
        directory.mkdir()
        for name in assets.expected_names('linux-x86', TAG):
            (directory / name).write_bytes(b'archive')
        os.environ.update(TARGET_REF=TAG, TARGET_COMMIT=COMMIT, PLATFORM='linux-x86', GITHUB_REPOSITORY=REPO)
        with patch('sys.argv', ['release-assets.py', 'record']):
            with patch.object(assets.plan, 'commit', return_value=BUILDER), self.assertRaisesRegex(ValueError, 'checkout'):
                assets.main()
            self.assertFalse((directory / assets.MANIFEST).exists())
            with patch.object(assets.plan, 'commit', return_value=COMMIT):
                assets.main()
        manifest = json.loads((directory / assets.MANIFEST).read_bytes())
        self.assertEqual(manifest, assets.describe(directory, TAG, COMMIT, 'linux-x86', '34', 'repair'))

    def test_explicit_source_cannot_silently_supply_no_manifests(self):
        self.artifact('macos-arm64')
        os.environ.update(SOURCE_RUN_ID='12', SOURCE_OPERATION='repair', REQUESTED_RUN_ID='12')
        with self.assertRaisesRegex(ValueError, 'No verified'):
            self.stage('macos-arm64')
        self.assertEqual(self.writes, [])

    def test_full_release_checks_all_ten_and_removes_only_private_index(self):
        for platform in assets.plan.ASSETS:
            self.artifact(platform)
        self.assertEqual(self.stage('all'), dict(release_id='7', fresh='true', missing='0'))
        self.assertIn(assets.INDEX, self.remote)
        assets.finalize(REPO, TAG, COMMIT, 7)
        self.assertEqual(len(self.remote), 10)
        self.assertIn('WhiteLanguage-Windows-x32-Setup-0.3.8-alpha2.exe', self.remote)
        self.assertIn('WhiteLanguage-Windows-x64-Portable-0.3.8-alpha2.zip', self.remote)
        self.assertIn('whitelang-linux-armv7-0.3.8-alpha2.tar.gz', self.remote)
        self.assertFalse(any(name.endswith('.json') for name in self.remote))

    def test_repair_preserves_verified_draft_and_ignores_cross_build_host(self):
        for platform in set(assets.plan.ASSETS) - {'linux-armv7', 'macos-x64'}:
            self.artifact(platform, recovered=True)
        self.artifact('macos-x64')
        self.assertEqual(self.stage('macos-x64')['missing'], '1')
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            assets.finalize(REPO, TAG, COMMIT, 7)
        first = self.remote.copy()
        # A subsequent run still works after the original Actions artifacts expire.
        Path('current_assets').rename('first_build')
        os.environ.update(SOURCE_RUN_ID='', GITHUB_RUN_ID='35')
        self.artifact('linux-armv7', run_id='35')
        self.artifact('linux-x64', run_id='35')
        self.assertEqual(self.stage('linux-armv7')['missing'], '0')
        assets.finalize(REPO, TAG, COMMIT, 7)
        del first[assets.INDEX]
        self.assertEqual({key: self.remote[key] for key in first}, first)
        self.assertEqual(len(self.remote), 10)

    def test_same_name_wrong_source_and_validate_manifests_never_reach_upload(self):
        for platform in set(assets.plan.ASSETS) - {'linux-x64', 'macos-arm64'}:
            self.artifact(platform, recovered=True)
        path = self.artifact('linux-x64', recovered=True)
        self.artifact('macos-arm64')
        manifest = path / assets.MANIFEST
        good = json.loads(manifest.read_bytes())
        for change in [dict(commit=BUILDER), dict(version='v0.3.7'), dict(platform='linux-x86'),
                       dict(run_id='99'), dict(operation='validate'), dict(schema=0)]:
            manifest.write_text(json.dumps(dict(good, **change)))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'identity'):
                self.stage('macos-arm64')
        os.environ.update(SOURCE_OPERATION='repair', REQUESTED_RUN_ID='12')
        manifest.write_text(json.dumps(dict(good, operation='validate')))
        with self.assertRaises(ValueError):
            self.stage('macos-arm64')
        self.assertEqual(self.writes, [])

    def test_partial_or_modified_windows_artifacts_are_rejected_before_draft_creation(self):
        path = self.artifact('windows-x64')
        portable = next(path.glob('*.zip'))
        original = portable.read_bytes()
        for invalid in [b'X' * len(original), original + b'!', b'']:
            portable.write_bytes(invalid)
            with self.assertRaises(ValueError):
                self.stage('windows-x64')
        portable.unlink()
        with self.assertRaises(ValueError):
            self.stage('windows-x64')
        portable.write_bytes(original)
        (path / 'unexpected.exe').touch()
        with self.assertRaises(ValueError):
            self.stage('windows-x64')
        (path / 'unexpected.exe').unlink()
        (path / assets.MANIFEST).unlink()
        with self.assertRaisesRegex(ValueError, 'manifest'):
            self.stage('windows-x64')
        self.assertEqual(self.writes, [])

    def test_repair_requires_the_original_native_suite_even_when_rebuilding_another_host(self):
        hosts = ['windows-x64', 'linux-x64', 'macos-arm64', 'linux-arm64']
        os.environ['NATIVE_PLATFORMS'] = json.dumps(hosts)
        self.artifact('macos-x64')
        for host in set(assets.plan.ASSETS) - {'macos-x64'}:
            self.artifact(host, recovered=True)
        self.job_pages = [
            dict(jobs=[dict(name='White bootstrap and tests on macos-arm64', conclusion='failure'),
                       dict(name='Build for macos-arm64', conclusion='success'),
                       dict(name='White bootstrap and tests on windows-x64', conclusion='skipped')]),
            dict(jobs=[dict(name='White bootstrap and tests on linux-arm64', conclusion='success')]),
        ]
        # Windows contributes both an installer and a portable archive.
        self.assertEqual(self.stage('macos-x64')['missing'], '4')
        self.assertEqual(set(json.loads(self.remote[assets.INDEX])),
                         set(assets.plan.ASSETS) - {'windows-x64', 'linux-x64', 'macos-arm64'})
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            assets.finalize(REPO, TAG, COMMIT, 7)

    def test_recovery_never_replaces_the_requested_platform_or_an_earlier_repair(self):
        self.artifact('linux-x64')
        self.stage('linux-x64')
        old = self.remote['whitelang-linux-x64-0.3.8-alpha2.tar.gz']
        Path('current_assets').rename('first_build')
        self.artifact('linux-x64', recovered=True)
        self.artifact('linux-x86', recovered=True)
        self.artifact('windows-x32', recovered=True)
        self.assertEqual(self.stage('linux-x86')['fresh'], 'false')
        self.assertEqual(self.remote['whitelang-linux-x64-0.3.8-alpha2.tar.gz'], old)
        self.assertNotIn('whitelang-linux-x86-0.3.8-alpha2.tar.gz', self.remote)

    def test_published_release_and_unproven_draft_cannot_be_repaired_in_place(self):
        self.artifact('linux-arm64')
        self.exists = self.published = True
        with self.assertRaisesRegex(ValueError, 'published'):
            self.stage('linux-arm64')
        self.published = False
        self.remote['whitelang-linux-x86-0.3.8-alpha2.tar.gz'] = b'unknown'
        with self.assertRaisesRegex(ValueError, 'Unverified'):
            self.stage('linux-arm64')
        self.assertEqual(self.writes, [])

    def test_existing_draft_must_match_source_and_digests(self):
        self.artifact('linux-x64')
        self.stage('linux-x64')
        self.writes.clear()
        original = self.remote.copy()
        for key, value in [('commit', BUILDER), ('operation', 'validate'), ('version', 'v0.3.7')]:
            bundles = json.loads(original[assets.INDEX])
            bundles['linux-x64'][key] = value
            self.remote[assets.INDEX] = json.dumps(bundles).encode()
            with self.assertRaisesRegex(ValueError, 'draft identity'):
                self.stage('linux-x64')
        self.remote = original
        self.remote['whitelang-linux-x64-0.3.8-alpha2.tar.gz'] = b'different'
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.stage('linux-x64')
        self.assertEqual(self.writes, [])

    def test_server_side_changes_block_finalization(self):
        for platform in assets.plan.ASSETS:
            self.artifact(platform)
        self.stage('all')
        self.writes.clear()
        original = self.remote.copy()
        for name in (assets.INDEX, 'whitelang-macos-x64-0.3.8-alpha2.tar.gz', 'unexpected.bin'):
            self.remote = original.copy()
            self.remote[name] = b'modified'
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                assets.finalize(REPO, TAG, COMMIT, 7)
        self.assertEqual(self.writes, [])


if __name__ == '__main__':
    unittest.main()
