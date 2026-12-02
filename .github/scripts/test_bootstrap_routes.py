"""A merge release must build through its declared source parent, then the merge."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

import test_workflows as helpers

SCRIPTS = helpers.SCRIPTS
plan = helpers.plan
resume = helpers.load('bootstrap-resume')


class Routes(helpers.History):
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
        self.assertEqual(workflow.count('--route-file'), 4)
        self.assertEqual(workflow.count('--route-file ../.github/bootstrap-routes.json'), 2)
        self.assertIn('--target "$FINAL_COMMIT" --route-file', workflow)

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
