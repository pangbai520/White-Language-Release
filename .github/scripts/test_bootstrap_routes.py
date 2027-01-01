"""A merge release must build through its declared source parent, then the merge."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch

import test_workflows as helpers

SCRIPTS = helpers.SCRIPTS
plan = helpers.plan
resume = helpers.load('bootstrap-resume')


class Routes(helpers.History):
    def test_alpha4_candidates_follow_alpha3_only_until_the_next_tag(self):
        tag = 'v0.3.8-alpha3'
        seed = self.change('src/wlc.wl', 'alpha3 seed')
        self.git('tag', tag)
        last = self.change('src/wlc.wl', 'last llvm default')
        source = self.change('src/wlc.wl', 'native default')
        candidate = self.change('README.md', 'candidate')
        path = self.repo / 'routes.json'
        path.write_text(json.dumps({last: dict(mode='linear', seed=seed, release=tag)}))
        with patch.object(plan, 'LAST_LLVM_DEFAULT', last):
            self.assertFalse(plan.native_defaults(self.repo, last))
            self.assertTrue(plan.native_defaults(self.repo, candidate))
            self.assertIsNone(plan.load_route(self.repo, seed, path))
            route = plan.load_route(self.repo, candidate, path)
            self.assertEqual(route['commits'], [last, source, candidate])
            self.assertEqual(route['target'], candidate)
            self.assertEqual(route['release'], tag)
            self.git('tag', 'v0.3.8-alpha4')
            self.assertEqual(plan.load_route(self.repo, candidate, path), route)
            later = self.change('src/wlc.wl', 'after alpha4')
            self.assertIsNone(plan.load_route(self.repo, later, path))
            self.assertTrue(plan.native_defaults(self.repo, later))

    def test_native_hosts_follow_the_requested_matrix_and_keep_old_repairs(self):
        workflow = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
        self.assertIn('name: White bootstrap and tests on ${{ matrix.os_name }}', workflow)
        self.assertIn('native_platforms: ${{ steps.bootstrap.outputs.native_platforms }}', workflow)
        self.assertIn('NATIVE_PLATFORMS: ${{ needs.prepare-release.outputs.native_platforms }}', workflow)
        builds = json.loads(re.search(r"all_targets='([^']+)'", workflow)[1])
        tag = 'v0.3.8-alpha3'
        seed = self.change('std/lib.wl', 'seed std')
        self.git('tag', tag)
        final = self.change('src/wlc.wl', 'target')
        for old in (self.base, seed):
            self.assertEqual(plan.native_platforms(self.repo, old, 'repair'), [])
        for op in ('validate', 'repair', ''):
            hosts = plan.native_platforms(self.repo, final, op)
            rows = plan.native_matrix(tag, builds, hosts)
            by_host = {row['os_name']: row for row in rows}
            self.assertEqual(set(by_host), {'windows-x64', 'linux-x64', 'linux-arm64', 'macos-arm64'})
            self.assertEqual(by_host['macos-arm64']['runner'], 'macos-15')
            self.assertEqual(by_host['windows-x64']['seed_asset'], 'WhiteLanguage-Windows-x64-Portable-0.3.8-alpha3.zip')
            self.assertEqual(by_host['linux-arm64']['seed_asset'], 'whitelang-linux-arm64-0.3.8-alpha3.tar.gz')
            for row in builds:
                expected = [by_host[row['os_name']]] if row['os_name'] in by_host else []
                self.assertEqual(plan.native_matrix(tag, [row], hosts), expected)

    def test_native_step_uses_checked_sources_and_bridges_setenv_before_the_target(self):
        bash = helpers.bash_program()
        if not bash:
            self.skipTest('Bash is required to exercise the release step')
        workflow = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
        step = workflow.split('      - name: Bootstrap and run the White suite without LLVM\n', 1)[1]
        body = textwrap.dedent(step.split('        run: |\n', 1)[1].split('      - name:', 1)[0])
        self.change('std/lib.wl', 'old std')
        tables = ['src/linker/elf/system.wl', 'src/linker/macho/executable.wl']
        for path in tables:
            self.change(path, 'old linker')
        base = self.git('rev-parse', 'HEAD')
        middle = self.change('src/wlc.wl', 'parent')
        for path in tables + ['std/lib.wl', 'src/wlc.wl']:
            (self.repo / path).write_text('setenv\n')
        self.git('commit', '-am', 'use setenv')
        target = self.git('rev-parse', 'HEAD')
        body = body.replace('377e441b826fbb48b062424fdc24bf99ca3ca41a', target)
        # Run the actual planner and archive commands in a disposable checkout.
        for host in ('Linux', 'macOS', 'Windows'):
            root = self.repo / host
            scripts = root / '.github/scripts'
            scripts.mkdir(parents=True)
            shutil.copyfile(SCRIPTS / 'bootstrap-plan.py', scripts / 'bootstrap-plan.py')
            (scripts.parent / 'bootstrap-routes.json').write_text('{}')
            self.git('clone', '-q', '--no-hardlinks', '.', host + '/source_repo')
            script = '''python() {
                if [[ "$1" == -B ]]; then printf '%s\\n' "$@"; else "$PYTHON" "$@"; fi
            }
            ''' + body
            env = dict(os.environ, TARGET_COMMIT=target, SOURCE_BASE_COMMIT=base, RUNNER_OS=host,
                       NATIVE_DEFAULTS='true',
                       SEED_ASSET='seed.tar.gz', PYTHON=Path(sys.executable).as_posix())
            result = subprocess.run([bash, '-s'], cwd=root, env=env, input=script, text=True,
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = result.stdout.splitlines()
            self.assertIn('--native-only', args)
            self.assertIn('--test-defaults', args)
            self.assertEqual(args[args.index('--linker') + 1], 'white')
            self.assertEqual(args[args.index('--levels')+1:args.index('--bootstrap-source')], ['O0', 'O2', 'Oz'])
            expected = ['route/' + middle] + ([] if host == 'Windows' else ['route/setenv'])
            self.assertEqual([args[i+1] for i, flag in enumerate(args) if flag == '--bootstrap-source'], expected)
            self.assertEqual((root / 'source_repo/src/wlc.wl').read_text(), 'setenv\n')
            if host != 'Windows':
                bridge = root / 'route/setenv'
                self.assertEqual((bridge / 'src/wlc.wl').read_text(), 'parent\n')
                self.assertEqual((bridge / 'std/lib.wl').read_text(), 'old std\n')
                for path in tables:
                    self.assertEqual((bridge / path).read_text(), 'setenv\n')

    def test_linear_prerelease_replays_every_generation_and_resumes_only_after_seed(self):
        tag = 'v0.3.8-alpha2'
        seed = self.change('src/wlc.wl', 'published seed')
        self.git('tag', tag)
        first = self.change('src/wlc.wl', 'compiler change')
        self.change('README.md', 'documentation')
        final = self.change('std/new.wl', 'library change')
        path = self.repo / 'routes.json'
        path.write_text(json.dumps({final: dict(mode='linear', seed=seed, release=tag)}))
        route = plan.load_route(self.repo, final, path)
        alpha = self.release(tag)
        alpha['prerelease'] = True
        stable = self.release('v0.3.6')
        self.assertEqual(plan.choose_seed(self.repo, final, [stable, alpha], ['linux-x64'], route),
                         (tag, seed, final))
        self.assertEqual(plan.ordered_commits(self.repo, seed, final, route), [first, final])
        with self.assertRaisesRegex(ValueError, 'No fallback'):
            plan.choose_seed(self.repo, final, [stable, alpha], ['macos-arm64'], route)
        with self.assertRaisesRegex(ValueError, 'No fallback'):
            plan.choose_seed(self.repo, final, [stable], ['linux-x64'], route)

        assets = [dict(name='linux-x64-0.3.8-alpha2-snapshot-' + oid[:7] + '.tar.gz')
                  for oid in (self.base, seed, first)]
        releases = [dict(tag_name=tag + '-snapshots', assets=assets[:2])]
        self.assertIsNone(resume.select_snapshot(self.repo, final, tag, 'linux-x64', releases, route))
        releases[0]['assets'] = assets
        selected = resume.select_snapshot(self.repo, final, tag, 'linux-x64', releases, route)
        self.assertEqual(selected['commit'], first)
        self.assertEqual(selected['commits'], [final])

    def test_linear_route_rejects_wrong_tag_non_ancestor_and_divergent_source(self):
        code, endpoint, side, final, path = self.route_fixture()
        self.git('tag', 'v0.3.8-alpha2', side)
        for leaf, seed, tag, message in ((endpoint, side, 'v0.3.8-alpha2', 'ancestor'),
                                         (final, self.base, 'v0.3.8-alpha2', 'does not match'),
                                         (final, self.base, 'v0.3.6', 'diverge')):
            path.write_text(json.dumps({leaf: dict(mode='linear', seed=seed, release=tag)}))
            with self.assertRaisesRegex(ValueError, message):
                plan.load_route(self.repo, leaf, path)

    def bridge_fixture(self):
        code, endpoint, seed, final, path = self.route_fixture()
        self.git('tag', 'v0.3.8-alpha1', seed)
        config = dict(mode='bridge', seed=seed, release='v0.3.8-alpha1', entry=code, steps=[endpoint])
        path.write_text(json.dumps({final: config}))
        return code, endpoint, seed, final, path, config

    def test_bridge_replays_source_chain_and_rebuilds_merge(self):
        code, endpoint, seed, final, path, config = self.bridge_fixture()
        route = plan.load_route(self.repo, final, path)
        self.assertEqual(plan.ordered_commits(self.repo, seed, final, route), [code, endpoint, final])
        self.assertEqual(plan.ordered_commits(self.repo, code, final, route), [endpoint, final])
        self.assertEqual(plan.ordered_commits(self.repo, endpoint, final, route), [final])
        # Without the explicit edge, the old divergence check still applies.
        with self.assertRaisesRegex(ValueError, 'diverge'):
            plan.ordered_commits(self.repo, seed, final)
        for wrong in [self.base, final]:
            with self.assertRaisesRegex(ValueError, 'outside'):
                plan.ordered_commits(self.repo, wrong, final, route)

    def test_extension_keeps_original_bridge_and_accepts_old_merge_seed(self):
        code, endpoint, seed, final, path, config = self.bridge_fixture()
        fixed = self.change('src/repair.wl', 'repair')
        path.write_text(json.dumps({final: config, fixed: {'extends': final}}))
        route = plan.load_route(self.repo, fixed, path)
        self.assertEqual(route['release'], 'v0.3.8-alpha1')
        self.assertEqual(plan.ordered_commits(self.repo, seed, fixed, route), [code, endpoint, final, fixed])
        self.assertEqual(plan.ordered_commits(self.repo, final, fixed, route), [fixed])
        releases = [dict(tag_name='v0.3.8-alpha2-snapshots', draft=False, assets=[
            dict(name='linux-x64-0.3.8-alpha2-snapshot-'+final[:7]+'.tar.gz')])]
        selected = resume.select_snapshot(self.repo, fixed, 'v0.3.8-alpha2', 'linux-x64', releases, route)
        self.assertEqual(selected['commits'], [fixed])

    def test_extension_rejects_missing_bridge_and_backward_or_divergent_paths(self):
        code, endpoint, seed, final, path, config = self.bridge_fixture()
        fixed = self.change('src/repair.wl', 'repair')
        for earlier, error in ((endpoint, 'existing bridge'), (fixed, 'move forward'), (final[:7], 'exact earlier')):
            with self.subTest(earlier=earlier):
                path.write_text(json.dumps({final: config, fixed: {'extends': earlier}}))
                with self.assertRaisesRegex(ValueError, error):
                    plan.load_route(self.repo, fixed, path)
        self.git('checkout', '-b', 'second-repair', final)
        second = self.change('src/second-repair.wl', 'second repair')
        self.git('merge', '--no-ff', fixed, '-m', 'divergent source repairs')
        target = self.git('rev-parse', 'HEAD')
        path.write_text(json.dumps({final: config, target: {'extends': final}}))
        with self.assertRaisesRegex(ValueError, 'diverge'):
            plan.load_route(self.repo, target, path)

    def test_bridge_rejects_skipped_entry_wrong_seed_parent_and_tree(self):
        code, endpoint, seed, final, path, config = self.bridge_fixture()
        cases = [
            (dict(entry=endpoint), 'first commit'),
            (dict(entry=code[:7]), 'full entry'),
            (dict(seed=self.base), 'does not match'),
            (dict(seed=self.base, release='v0.3.6'), 'final merge parent'),
            (dict(steps=[code]), 'forward'),
            (dict(steps=[seed]), 'first commit|lead forward'),
            (dict(steps=[endpoint, code]), 'forward'),
            (dict(mode='typo'), 'Unknown'),
        ]
        for change, error in cases:
            with self.subTest(change=change):
                path.write_text(json.dumps({final: dict(config, **change)}))
                with self.assertRaisesRegex(ValueError, error):
                    plan.load_route(self.repo, final, path)
        self.git('checkout', '--detach', final)
        self.change('src/merge-only.wl', 'merge-only source')
        self.git('reset', '--soft', final)
        self.git('commit', '--amend', '--no-edit')
        changed_merge = self.git('rev-parse', 'HEAD')
        path.write_text(json.dumps({changed_merge: config}))
        with self.assertRaisesRegex(ValueError, 'identical trees'):
            plan.load_route(self.repo, changed_merge, path)

    def test_bridge_pins_alpha_and_restores_only_route_snapshots(self):
        code, endpoint, seed, final, path, config = self.bridge_fixture()
        route = plan.load_route(self.repo, final, path)
        alpha = self.release('v0.3.8-alpha1')
        alpha['prerelease'] = True
        stable = self.release('v0.3.6')
        self.assertEqual(plan.choose_seed(self.repo, final, [stable, alpha], ['linux-x64'], route)[1], seed)
        with self.assertRaisesRegex(ValueError, 'No fallback'):
            plan.choose_seed(self.repo, final, [stable], ['linux-x64'], route)
        alpha['assets'] = []
        with self.assertRaisesRegex(ValueError, 'No fallback'):
            plan.choose_seed(self.repo, final, [alpha], ['linux-x64'], route)
        assets = [dict(name='linux-x64-0.3.8-alpha2-snapshot-' + oid[:7] + '.tar.gz')
                  for oid in [self.base, code, endpoint]]
        releases = [dict(tag_name='v0.3.8-alpha2-snapshots', draft=False, assets=assets)]
        selected = resume.select_snapshot(self.repo, final, 'v0.3.8-alpha2', 'linux-x64', releases, route)
        self.assertEqual(selected['commit'], endpoint)
        self.assertEqual(selected['commits'], [final])
        releases[0]['assets'] = assets[:2]
        self.assertEqual(resume.select_snapshot(self.repo, final, 'v0.3.8-alpha2', 'linux-x64', releases, route)['commits'], [endpoint, final])
        releases[0]['assets'] = assets[:1]
        self.assertIsNone(resume.select_snapshot(self.repo, final, 'v0.3.8-alpha2', 'linux-x64', releases, route))

    def test_bridge_cli_uses_published_seed_and_final_merge(self):
        code, endpoint, seed, final, path, config = self.bridge_fixture()
        releases = self.repo / 'releases.json'
        alpha = self.release('v0.3.8-alpha1')
        alpha['prerelease'] = True
        releases.write_text(json.dumps([alpha, self.release('v0.3.6')]))
        output = self.repo / 'github-output'
        subprocess.run([sys.executable, str(SCRIPTS/'bootstrap-plan.py'), 'select',
                        '--source', str(self.repo), '--target', final, '--route-file', str(path),
                        '--releases', str(releases), '--platforms', 'linux-x64',
                        '--github-output', str(output)], check=True, capture_output=True)
        fields = dict(line.split('=', 1) for line in output.read_text().splitlines())
        self.assertEqual(fields['bootstrap_tag'], 'v0.3.8-alpha1')
        self.assertEqual(fields['source_base_commit'], seed)
        self.assertEqual(fields['target_commit'], final)
        result = subprocess.run([sys.executable, str(SCRIPTS/'bootstrap-plan.py'), 'order',
                                 '--source', str(self.repo), '--base', seed, '--target', final,
                                 '--route-file', str(path)], capture_output=True, check=True)
        self.assertEqual(result.stdout, ('\n'.join([code, endpoint, final])+'\n').encode())

    def test_pinned_alpha_builds_final_source_without_history_replay(self):
        code, endpoint, side, final, path = self.route_fixture()
        self.git('tag', 'v0.3.8-alpha1', side)
        path.write_text(json.dumps({final: dict(mode='direct', seed=side, release='v0.3.8-alpha1')}))
        route = plan.load_route(self.repo, final, path)
        self.assertEqual(plan.ordered_commits(self.repo, side, final, route), [final])
        alpha = self.release('v0.3.8-alpha1')
        alpha['prerelease'] = True
        stable = self.release('v0.3.6')
        self.assertEqual(plan.choose_seed(self.repo, final, [stable, alpha], ['linux-x64'], route)[0], 'v0.3.8-alpha1')
        with self.assertRaisesRegex(ValueError, 'No fallback'):
            plan.choose_seed(self.repo, final, [stable], ['linux-x64'], route)
        alpha['draft'] = True
        with self.assertRaisesRegex(ValueError, 'No fallback'):
            plan.choose_seed(self.repo, final, [alpha], ['linux-x64'], route)
        with self.assertRaisesRegex(ValueError, 'outside'):
            plan.ordered_commits(self.repo, self.base, final, route)
        releases = [dict(tag_name='v0.3.8-alpha2-snapshots', draft=False, assets=[
            dict(name='linux-x64-0.3.8-alpha2-snapshot-'+endpoint[:7]+'.tar.gz')])]
        self.assertIsNone(resume.select_snapshot(self.repo, final, 'v0.3.8-alpha2', 'linux-x64', releases, route))
        path.write_text(json.dumps({final: dict(mode='direct', seed=self.base, release='v0.3.8-alpha1')}))
        with self.assertRaisesRegex(ValueError, 'does not match'):
            plan.load_route(self.repo, final, path)

    # Reuse the Git fixture without inheriting its test methods a second time.
    def route_fixture(self):
        self.git('checkout', '-b', 'compiler')
        code = self.change('src/compiler.wl', 'compiler')
        self.change('README.md', 'docs')
        endpoint = self.change('src/compiler.wl', 'compiler endpoint')
        self.git('checkout', 'main')
        side = self.change('src/side.wl', 'old main')
        self.git('merge', '--no-ff', 'compiler', '-m', 'merge compiler')
        # Keep both parents, but make the merge's exact tree the compiler tree.
        self.git('read-tree', '--reset', '-u', endpoint)
        self.git('commit', '--amend', '--no-edit')
        final = self.git('rev-parse', 'HEAD')
        path = self.repo / 'routes.json'
        path.write_text(json.dumps({final: dict(seed=self.base, steps=[endpoint])}))
        return code, endpoint, side, final, path

    def test_explicit_parent_path_and_final_merge(self):
        code, endpoint, side, final, path = self.route_fixture()
        route = plan.load_route(self.repo, final, path)
        self.assertEqual(plan.ordered_commits(self.repo, self.base, final, route), [code, endpoint, final])
        self.assertEqual(plan.ordered_commits(self.repo, code, final, route), [endpoint, final])
        self.assertEqual(plan.ordered_commits(self.repo, endpoint, final, route), [final])
        for wrong in [side, final]:
            with self.assertRaisesRegex(ValueError, 'outside'):
                plan.ordered_commits(self.repo, wrong, final, route)
        with self.assertRaisesRegex(ValueError, 'diverge'):
            plan.ordered_commits(self.repo, self.base, final)
        self.assertIsNone(plan.load_route(self.repo, endpoint, path))

    def test_wrong_parent_tree_seed_and_backward_steps(self):
        code, endpoint, side, final, path = self.route_fixture()
        for seed, steps, error in [(self.base, [code], 'direct parent'),
                                   (self.base, [side], 'identical trees'),
                                   (side, [endpoint], 'forward'),
                                   (self.base, [endpoint, code], 'forward')]:
            path.write_text(json.dumps({final: dict(seed=seed, steps=steps)}))
            with self.assertRaisesRegex(ValueError, error):
                plan.load_route(self.repo, final, path)

    def test_seed_selection_honors_route_source(self):
        code, endpoint, side, final, path = self.route_fixture()
        self.git('tag', 'v0.3.7', side)
        route = plan.load_route(self.repo, final, path)
        releases = [self.release('v0.3.6'), self.release('v0.3.7')]
        self.assertEqual(plan.choose_seed(self.repo, final, releases, ['linux-x64'], route)[0], 'v0.3.6')
        with self.assertRaisesRegex(ValueError, 'stable ancestor'):
            plan.choose_seed(self.repo, final, releases[1:], ['linux-x64'], route)

    def test_snapshot_recovery_cannot_enter_other_merge_parent(self):
        code, endpoint, side, final, path = self.route_fixture()
        route = plan.load_route(self.repo, final, path)
        assets = [dict(name='linux-x64-0.3.8-alpha2-snapshot-' + oid[:7] + '.tar.gz') for oid in [side, code, endpoint]]
        releases = [dict(tag_name='v0.3.8-alpha2-snapshots', draft=False, assets=assets)]
        selected = resume.select_snapshot(self.repo, final, 'v0.3.8-alpha2', 'linux-x64', releases, route)
        self.assertEqual(selected['commit'], endpoint)
        self.assertEqual(selected['commits'], [final])
        releases[0]['assets'] = assets[:1]
        self.assertIsNone(resume.select_snapshot(self.repo, final, 'v0.3.8-alpha2', 'linux-x64', releases, route))

    def test_order_cli_and_all_workflow_callers_use_route(self):
        code, endpoint, side, final, path = self.route_fixture()
        result = subprocess.run([sys.executable, str(SCRIPTS/'bootstrap-plan.py'), 'order',
                                 '--source', str(self.repo), '--base', self.base, '--target', final,
                                 '--route-file', str(path)], capture_output=True, check=True)
        self.assertEqual(result.stdout, ('\n'.join([code, endpoint, final])+'\n').encode())
        workflow = (SCRIPTS.parent/'workflows/release.yml').read_text(encoding='utf-8')
        self.assertEqual(workflow.count('--route-file'), 5)
        self.assertEqual(workflow.count('--route-file ../.github/bootstrap-routes.json'), 2)
        self.assertIn('--target "$FINAL_COMMIT" --route-file', workflow)
        for name in ['release.yml', 'wir-validation.yml']:
            text = (SCRIPTS.parent/'workflows'/name).read_text(encoding='utf-8')
            self.assertNotIn('macos-14', text)
            self.assertIn('macos-15-intel', text)
            self.assertIn('"runner":"macos-15"', text)

    def test_select_cli_binds_version_metadata_to_merge(self):
        code, endpoint, side, final, path = self.route_fixture()
        releases = self.repo/'releases.json'
        releases.write_text(json.dumps([self.release('v0.3.6')]))
        output = self.repo/'github-output'
        subprocess.run([sys.executable, str(SCRIPTS/'bootstrap-plan.py'), 'select',
                        '--source', str(self.repo), '--target', final, '--route-file', str(path),
                        '--releases', str(releases), '--platforms', 'linux-x64',
                        '--github-output', str(output)], check=True, capture_output=True)
        fields = dict(line.split('=', 1) for line in output.read_text().splitlines())
        self.assertEqual(fields['target_commit'], final)
        self.assertEqual(fields['source_base_commit'], self.base)

    def test_route_requires_full_commits_and_a_merge(self):
        code, endpoint, side, final, path = self.route_fixture()
        for value in [dict(seed=self.base[:7], steps=[endpoint]),
                      dict(seed=self.base, steps=endpoint), []]:
            path.write_text(json.dumps({final: value}))
            with self.assertRaises(ValueError):
                plan.load_route(self.repo, final, path)
        path.write_text(json.dumps({endpoint: dict(seed=self.base, steps=[code])}))
        with self.assertRaisesRegex(ValueError, 'direct parent'):
            plan.load_route(self.repo, endpoint, path)


# Only the fixture helpers above are inherited, keep the original suite separate.
for name in list(helpers.History.__dict__):
    if name.startswith('test_'):
        setattr(Routes, name, None)

if __name__ == '__main__':
    unittest.main()
