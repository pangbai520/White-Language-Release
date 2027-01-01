"""Local regressions for release planning, deadlines and diagnostic handling."""
import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = load("bootstrap-plan")
machine = load("validate-machine")
native_compiler = load("build-native-compiler")
macos_lld = load("macos-lld")
workspace = load("bootstrap-workspace")
checkpoint = load("compiler-checkpoint")


class WindowsToolchain(unittest.TestCase):
    def test_extract_toolchain_and_bootstrap_without_unzip(self):
        workflows = SCRIPTS.parent / "workflows"
        cases = [("release.yml", "llvm_full", ".llvm-cache/windows-x64/llvm.zip"),
                 ("release.yml", "boot_env", "boot_dl/portable.zip"),
                 ("wir-validation.yml", "bootstrap", "download/portable.zip")]
        for workflow, destination, archive in cases:
            with self.subTest(destination=destination), tempfile.TemporaryDirectory() as tmp:
                content = (workflows / workflow).read_text(encoding="utf-8")
                self.assertNotIn("unzip ", content)
                command = re.search(r'python -m zipfile -e (.*?) ' + destination + r'\b', content)
                self.assertIsNotNone(command)
                arg = command[1].strip('"').replace("${{ matrix.os_name }}", "windows-x64")
                arg = arg.replace("${{ matrix.archive_name }}", "llvm.zip").replace("$ARCHIVE", archive)
                root = Path(tmp)
                (root / archive).parent.mkdir(parents=True)
                member = "llvm/bin/clang.exe" if destination == "llvm_full" else "bin/wlc.exe"
                with zipfile.ZipFile(root / archive, "w") as out:
                    out.writestr(member, b"compiler")
                path, = root.glob(arg)
                subprocess.run([sys.executable, "-m", "zipfile", "-e", path, destination], cwd=root, check=True)
                self.assertEqual((root / destination / member).read_bytes(), b"compiler")


class LinuxX86Toolchain(unittest.TestCase):
    def test_i386_builder_can_match_security_updates_in_the_base_image(self):
        bash = bash_program()
        if not bash:
            self.skipTest("Bash is required to run the apt source setup")
        setup = (SCRIPTS / "setup-linux-x86-clang.sh").read_text(encoding="utf-8")
        function = setup[setup.index("write_source()"):setup.index("export DEBIAN_FRONTEND")]
        with tempfile.TemporaryDirectory() as tmp:
            for scheme in ("http", "https"):
                script = function + f"sources=list\nwrite_source {scheme}\n"
                subprocess.run([bash, "-s"], input=script, cwd=tmp, text=True, check=True)
                lines = (Path(tmp) / "list").read_text().splitlines()
                prefix = f"deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] {scheme}://deb.debian.org/"
                self.assertEqual(lines, [prefix + "debian bookworm main", prefix + "debian bookworm-updates main",
                                         prefix + "debian-security bookworm-security main"])

    def test_i386_package_downloads_use_the_address_resolved_by_the_runner(self):
        workflow = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
        targets = json.loads(re.search(r"all_targets='([^']+)'", workflow)[1])
        runners = {target['os_name']: target['runner'] for target in targets}
        self.assertEqual(runners['linux-x86'], 'ubuntu-24.04')
        self.assertEqual(runners['linux-x64'], 'ubuntu-latest')
        commands = [line for line in workflow.replace('\\\n', '').splitlines()
                    if 'docker run --rm --platform linux/386' in line]
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertIn('--network host --add-host', ' '.join(command.split()))
            self.assertIn('--add-host "deb.debian.org:$DEBIAN_IPV4"', command)
        self.assertIn('getent ahostsv4 deb.debian.org', workflow)
        self.assertIn('echo "DEBIAN_IPV4=$DEBIAN_IPV4" >> "$GITHUB_ENV"', workflow)

    def test_i386_bundle_replaces_seed_tools_only_at_final_check(self):
        workflow = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
        stage = workflow.split('      - name: "[Linux x86] Stage the final Clang and LLD"', 1)[1].split('      - name:', 1)[0]
        self.assertIn("if: matrix.os_name == 'linux-x86'", stage)
        self.assertIn('i386/debian:bookworm-slim', stage)
        self.assertIn("grep -Fq 'i128:128'", stage)

        unix = workflow.split('      - name: "[Unix] Bootstrap Compiler & Build Runtime"', 1)[1].split('      - name:', 1)[0]
        promote = 'mv ../.linux-x86-llvm ../release_pkg/tools/llvm'
        self.assertEqual(unix.count(promote), 1)
        self.assertLess(unix.index('git checkout --detach "$FINAL_COMMIT"'), unix.index(promote))
        self.assertLess(unix.index(promote), unix.index('emit_compiler_ir "$WLC_CURRENT"'))
        self.assertIn('No native C runtime in this release; determinism check skipped.', unix)

    def test_cache_hit_still_uses_i386_tools_and_misses_old_i386_cache(self):
        workflow = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
        restore = workflow.split('      - name: Restore completed compiler bootstrap', 1)[1].split('      - name: Resume repair', 1)[0]
        self.assertIn("matrix.os_name == 'linux-x86' && format('-clang19-{0}-{1}', hashFiles('.github/scripts/setup-linux-x86-clang.sh'), steps.stage-linux-x86-tools.outputs.identity) || ''", restore)
        self.assertIn('if: steps.restore-compiler.outputs.cache-hit == \'true\'', restore)
        self.assertIn('if [ "${{ matrix.os_name }}" = linux-x86 ]; then', restore)
        self.assertIn('mv .linux-x86-llvm release_pkg/tools/llvm', restore)


def bash_program():
    bash = shutil.which("bash")
    if sys.platform == "win32":
        for parent in Path(shutil.which("git")).parents:
            candidate = parent / "bin/bash.exe"
            if candidate.is_file():
                return str(candidate)
    return bash


class History(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="white-ci-history-")
        self.addCleanup(self.directory.cleanup)
        self.repo = Path(self.directory.name)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "CI test")
        self.git("config", "user.email", "ci@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "tag.gpgsign", "false")
        self.git("config", "core.editor", "true")
        self.git("config", "core.autocrlf", "false")
        self.base = self.change("src/wlc.wl", "seed")
        self.git("tag", "v0.3.6")

    def git(self, *args):
        return plan.git(self.repo, *args).stdout.strip()

    def change(self, path, content):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content + "\n", encoding="utf-8")
        self.git("add", path)
        self.git("commit", "-m", content)
        return self.git("rev-parse", "HEAD")

    def release(self, tag, **kwargs):
        return dict(tag_name=tag, draft=False, prerelease=False,
                    assets=[dict(name=f"whitelang-linux-x64-{tag[1:]}.tar.gz")], **kwargs)

    def test_skip_docs_but_keep_final_release_commit(self):
        code = self.change("src/wlc.wl", "new compiler")
        self.change("README.md", "docs")
        final = self.change("README.md", "release docs")
        self.assertEqual(plan.ordered_commits(self.repo, self.base, final), [code, final])

    def test_readme_side_branch_does_not_roll_back_the_compiler(self):
        self.git("checkout", "-b", "compiler")
        code = self.change("src/wlc.wl", "new compiler")
        self.git("checkout", "main")
        self.change("README.md", "readme update")
        self.git("merge", "--no-ff", "compiler", "-m", "release merge")
        final = self.git("rev-parse", "HEAD")
        self.assertEqual(plan.ordered_commits(self.repo, self.base, final), [code, final])

    def test_source_side_branches_need_an_explicit_bridge(self):
        self.git("checkout", "-b", "compiler")
        self.change("src/branch.wl", "branch change")
        self.git("checkout", "main")
        self.change("src/main.wl", "main change")
        self.git("merge", "--no-ff", "compiler", "-m", "source merge")
        with self.assertRaisesRegex(ValueError, "diverge"):
            plan.ordered_commits(self.repo, self.base, "HEAD")

    def test_reject_non_ancestor_seed(self):
        self.git("checkout", "-b", "side")
        side = self.change("src/side.wl", "side")
        self.git("checkout", "main")
        final = self.change("src/wlc.wl", "main")
        with self.assertRaisesRegex(ValueError, "ancestor"):
            plan.ordered_commits(self.repo, side, final)

    def test_closest_stable_ancestor_with_matching_assets(self):
        self.change("src/wlc.wl", "stable")
        self.git("tag", "v0.3.7")
        self.change("src/wlc.wl", "alpha")
        self.git("tag", "v0.3.8-alpha1")
        self.change("src/wlc.wl", "draft")
        self.git("tag", "v0.3.8")
        final = self.change("src/wlc.wl", "target")
        releases = [self.release("v0.3.6"), self.release("v0.3.7"),
                    self.release("v0.3.8-alpha1"), self.release("v0.3.8")]
        releases[-1]["draft"] = True
        tag, base, target = plan.choose_seed(self.repo, final, releases, ["linux-x64"])
        self.assertEqual(tag, "v0.3.7")
        self.assertEqual(base, plan.commit(self.repo, tag))
        self.assertEqual(target, final)

    def test_missing_platform_assets_are_not_a_seed(self):
        final = self.change("src/wlc.wl", "target")
        with self.assertRaisesRegex(ValueError, "all requested platform assets"):
            plan.choose_seed(self.repo, final, [self.release("v0.3.6")], ["windows-x64"])

    def test_paginated_json_arrays_and_objects(self):
        values = [dict(tag_name="v0.3.6"), dict(tag_name="v0.3.7")]
        for data in (json.dumps(values), "\n".join(map(json.dumps, values)),
                     "\n".join(json.dumps([value]) for value in values)):
            self.assertEqual(list(plan.json_stream(data)), values)

    def test_order_cli_emits_lf_bytes(self):
        final = self.change("src/wlc.wl", "target")
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "bootstrap-plan.py"), "order",
                                 "--source", str(self.repo), "--base", self.base, "--target", final],
                                capture_output=True, check=True, timeout=15)
        self.assertEqual(result.stdout, (final + "\n").encode("ascii"))

    def test_bootstrap_loops_accept_crlf_and_reject_bad_revisions(self):
        bash = bash_program()
        if not bash:
            self.skipTest("Bash is unavailable")
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        prefixes = re.findall(r'for COMMIT in \$COMMITS; do\n(.*?)echo "-+"', workflow, re.DOTALL)
        self.assertEqual(len(prefixes), 2, "Expected Windows and Unix bootstrap loops")
        final = self.change("src/wlc.wl", "target")
        expected = [self.git("rev-parse", "--short", oid) for oid in (self.base, final)]
        for prefix in prefixes:
            script = 'for COMMIT in $TEST_COMMITS; do\n' + prefix + 'printf "%s\\n" "$SHORT_SHA"\ndone\n'
            for separator in ("\n", "\r\n"):
                payload = separator.join((self.base, final)) + separator
                result = subprocess.run([bash, "-e", "-s"], input=script.encode(), capture_output=True,
                                        cwd=self.repo, env={**os.environ, "TEST_COMMITS": payload}, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertEqual(result.stdout.decode().splitlines(), expected)
            result = subprocess.run([bash, "-e", "-s"], input=script.encode(), capture_output=True,
                                    cwd=self.repo, env={**os.environ, "TEST_COMMITS": "not-a-commit\r\n"}, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Invalid bootstrap commit", result.stdout)

    def select_targets(self, event="workflow_dispatch", tag="v0.3.8-alpha1"):
        bash = bash_program()
        if not bash:
            self.skipTest("Bash is unavailable")
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        match = re.search(r'      - name: Select build targets\n.*?        run: \|\n(.*?)(?=\n      - name:)',
                          workflow, re.DOTALL)
        self.assertIsNotNone(match)
        output = self.repo / ("outputs-" + event)
        env = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF="refs/tags/" + tag,
                   GITHUB_REF_NAME=tag, REQUESTED_OPERATION="repair", REQUESTED_TAG=tag,
                   REQUESTED_PLATFORM="all", GITHUB_OUTPUT=output.as_posix())
        result = subprocess.run([bash, "-e", "-s"], input=textwrap.dedent(match.group(1)).encode(),
                                env=env, cwd=self.repo, capture_output=True, timeout=15)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
        return result, values

    def test_all_repair_matches_a_full_tag_build(self):
        repair, repaired = self.select_targets()
        push, tagged = self.select_targets(event="push")
        self.assertEqual(repair.returncode, 0, repair.stderr.decode(errors="replace"))
        self.assertEqual(push.returncode, 0, push.stderr.decode(errors="replace"))
        self.assertEqual(repaired, tagged)
        platforms = {target["os_name"] for target in json.loads(repaired["matrix"])}
        self.assertEqual(platforms, {"windows-x64", "windows-x32", "macos-x64", "macos-arm64",
                                    "linux-x64", "linux-x86", "linux-arm64"})
        self.assertEqual(repaired["build_armv7"], "true")
        self.assertEqual(repaired["full_release"], "true")
        self.assertEqual(repaired["publish"], "true")
        self.assertEqual(repaired["prerelease"], "true")

    def test_all_repair_rejects_an_invalid_release_tag(self):
        result, outputs = self.select_targets(tag="invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outputs, {})
        self.assertIn(b"valid release_tag is required", result.stdout)


class Deadlines(unittest.TestCase):
    def run_command(self, seconds, code):
        return subprocess.run([sys.executable, str(SCRIPTS / "run-with-timeout.py"), str(seconds),
                               sys.executable, "-c", code], capture_output=True, timeout=25)

    def test_success_and_exit_status(self):
        self.assertEqual(self.run_command(5, "print('PASS:')").returncode, 0)
        self.assertEqual(self.run_command(5, "raise SystemExit(7)").returncode, 7)

    def test_timeout_terminates_descendants_holding_stdout(self):
        code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); time.sleep(60)"
        result = self.run_command(0.4, code)
        self.assertEqual(result.returncode, 124)
        self.assertIn(b"Timed out", result.stderr)


class LLVMAssets(unittest.TestCase):
    def test_cache_and_build_use_the_pinned_macos_archive(self):
        workflow = (SCRIPTS.parent / 'workflows/release.yml').read_text(encoding='utf-8')
        targets = json.loads(re.search(r"all_targets='([^']+)'", workflow).group(1))
        macos = next(target for target in targets if target['os_name'] == 'macos-arm64')
        self.assertEqual(macos['llvm_tag'], 'llvmorg-22.1.8')
        self.assertRegex(workflow, r'os_name: macos-arm64\n.*?\n.*?\n\s*#.*\n\s*llvm_tag: ' + re.escape(macos['llvm_tag']))
        scripts = re.findall(r'      - name: Find LLVM release asset\n.*?        run: \|\n(.*?)(?=\n      - name:)', workflow, re.S)
        self.assertEqual(len(scripts), 2)
        bash = bash_program()
        if not bash:
            self.skipTest('Bash is unavailable')
        mock = '''gh() {
          if [ -n "$LLVM_TAG" ]; then
            [ "$3" = "$LLVM_TAG" ] || return 2
          else
            [ "$3" = --repo ] || return 2
          fi
          printf '%s\\n' 'https://example.invalid/LLVM.tar.xz'
        }
        '''
        with tempfile.TemporaryDirectory(prefix='white-ci-llvm-asset-') as directory:
            for index, script in enumerate(scripts):
                self.assertIn('endswith("${{ matrix.asset_keyword }}")', script)
                script = textwrap.dedent(script).replace('${{ matrix.llvm_repo }}', macos['llvm_repo']).replace('${{ matrix.asset_keyword }}', macos['asset_keyword'])
                for tag in (macos['llvm_tag'], ''):
                    with self.subTest(step=index, tag=tag):
                        output = Path(directory) / f'output-{index}-{tag}'
                        result = subprocess.run([bash, '-e', '-s'], input=mock + script,
                                                env=dict(os.environ, LLVM_TAG=tag, GITHUB_OUTPUT=output.as_posix()),
                                                text=True, capture_output=True, timeout=15)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(output.read_text().strip(), 'url=https://example.invalid/LLVM.tar.xz')


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux package symlinks require Linux")
class LinuxLLDBBindings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="white llvm ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lib = self.root / "release_pkg/tools/llvm/lib"
        self.lib.mkdir(parents=True)
        self.library = self.lib / "liblldb.so"
        (self.lib / "liblldb.so.23").touch()
        self.library.symlink_to("liblldb.so.23")
        self.binding = self.lib / "_lldb.cpython-314-x86_64-linux-gnu.so"

    def trim(self, platform="linux-x64", *, fails=False):
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        step = workflow.split('      - name: "[Unix] Trim LLVM for release"', 1)[1]
        script = step.split("        run: |\n", 1)[1].split("      - name:", 1)[0]
        script = textwrap.dedent(script).replace("${{ matrix.os_name }}", platform)
        result = subprocess.run([bash_program(), "-eo", "pipefail", "-s"], input=script,
                                text=True, capture_output=True, cwd=self.root, timeout=15,
                                env=dict(os.environ, GITHUB_ENV=str(self.root / "env")))
        if fails:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LLDB", result.stderr + result.stdout)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rebase_flattened_bindings(self):
        for platform, arch in (("linux-x64", "x86_64"), ("linux-arm64", "aarch64")):
            with self.subTest(platform=platform):
                binding = self.lib / f"_lldb.cpython-314-{arch}-linux-gnu.so"
                binding.symlink_to("../../../../liblldb.so")
                self.trim(platform)
                self.assertEqual(os.readlink(binding), "liblldb.so")
                self.assertTrue(binding.samefile(self.library))
                self.trim(platform)
                self.assertEqual(os.readlink(binding), "liblldb.so")

    def test_reject_missing_library(self):
        self.library.unlink()
        self.binding.symlink_to("../../../../liblldb.so")
        self.trim(fails=True)

    def test_reject_outside_binding_and_indirect_escape(self):
        (self.root / "outside").touch()
        self.binding.symlink_to("../../../../outside")
        self.trim(fails=True)
        self.binding.unlink()
        self.binding.symlink_to("liblldb.so")
        self.library.unlink()
        self.library.symlink_to("../../../../outside")
        self.trim(fails=True)

    def test_preserve_other_libraries_and_regular_files(self):
        other = self.lib / "libclang.so"
        other.symlink_to("libclang.so.23")
        self.trim()
        self.binding.write_bytes(b"regular")
        self.trim()
        self.assertEqual(self.binding.read_bytes(), b"regular")
        self.assertEqual(os.readlink(other), "libclang.so.23")

    def test_leave_macos_layout_alone(self):
        self.binding.symlink_to("../../../../liblldb.so")
        self.trim("macos-arm64")
        self.assertEqual(os.readlink(self.binding), "../../../../liblldb.so")


class MacToolchain(unittest.TestCase):
    def setUp(self):
        self.bash = bash_program()
        if not self.bash:
            self.skipTest("Bash is unavailable")
        self.directory = tempfile.TemporaryDirectory(prefix="white-ci-mac-tools-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.llvm = self.root / "LLVM package"
        (self.llvm / "bin").mkdir(parents=True)
        self.executable("clang")

    def executable(self, name):
        path = self.llvm / "bin" / name
        path.write_text("#!/bin/sh\nprintf 'test tool version\\n'\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def setup_linker(self):
        return subprocess.run([self.bash, str(SCRIPTS / "setup-macos-linker.sh"), str(self.llvm)],
                              cwd=self.root, capture_output=True, timeout=15)

    def test_config_is_relocatable_and_repeatable(self):
        self.executable("ld64.lld")
        config = self.llvm / "bin/clang.cfg"
        config.write_text("-Wno-override-module\n", encoding="utf-8")
        target = self.llvm / "bin/arm64-apple-darwin.cfg"
        target.write_text("-mmacosx-version-min=11.0\n", encoding="utf-8")
        for repeat in range(2):
            result = self.setup_linker()
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        for file in (config, target):
            self.assertEqual(file.read_text().count("-fuse-ld=lld"), 1)
            self.assertNotIn(str(self.root), file.read_text())
        self.assertIn("-Wno-override-module", config.read_text())

    def test_generic_lld_supplies_the_macho_alias(self):
        self.executable("lld")
        result = self.setup_linker()
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertTrue((self.llvm / "bin/ld64.lld").is_file())

    def test_missing_lld_fails_instead_of_using_the_system_linker(self):
        result = self.setup_linker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"complete macOS LLVM toolchain", result.stderr)

    def test_conflicting_linker_config_is_rejected(self):
        self.executable("ld64.lld")
        (self.llvm / "bin/clang.cfg").write_text("-fuse-ld=/some/other/ld\n", encoding="utf-8")
        result = self.setup_linker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Conflicting linker selection", result.stderr)

    def test_matching_flag_does_not_hide_a_conflicting_path(self):
        self.executable("ld64.lld")
        (self.llvm / "bin/clang.cfg").write_text(
            "-fuse-ld=lld\n--ld-path=/some/other/ld\n", encoding="utf-8")
        result = self.setup_linker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Conflicting linker selection", result.stderr)

    def test_dylib_directories_are_preserved(self):
        library = self.root / "llvm_full/lib"
        (library / "c++").mkdir(parents=True)
        (library / "libc++.1.dylib").write_text("root runtime", encoding="utf-8")
        (library / "c++/libc++.1.dylib").write_text("private runtime", encoding="utf-8")
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        match = re.search(r'(find llvm_full -type f -o -type l \| while IFS= read -r library; do\n.*?\n          done)',
                          workflow, re.DOTALL)
        self.assertIsNotNone(match)
        script = textwrap.dedent(match.group(1)).replace('${{ matrix.os_name }}', "macos-arm64")
        result = subprocess.run([self.bash, "-e", "-s"], input=script.encode(), cwd=self.root,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        copied = self.root / "release_pkg/tools/llvm/lib"
        self.assertEqual((copied / "libc++.1.dylib").read_text(), "root runtime")
        self.assertEqual((copied / "c++/libc++.1.dylib").read_text(), "private runtime")


class MacLldBuild(unittest.TestCase):
    def test_full_upstream_versions(self):
        for line in ("clang version 18.1.8", "Homebrew clang version 20.1.7 (build 123)"):
            self.assertRegex(macos_lld.clang_version(line), r"^\d+\.\d+\.\d+$")

    def test_apple_and_development_versions_need_an_explicit_source(self):
        for line in ("Apple clang version 16.0.0", "clang version 23.0.0git", "clang version 18", ""):
            with self.subTest(line=line), self.assertRaises(ValueError):
                macos_lld.clang_version(line)

    def test_release_version_cannot_be_a_path_or_ref(self):
        for version in ("../18.1.8", "18.1.8;echo bad", "main", "18.1"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                macos_lld.release_version(version)

    def test_inspect_records_missing_linker_with_lf(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            output = directory / "output"
            with patch.object(macos_lld, "run", return_value="clang version 18.1.8\n"):
                macos_lld.inspect(directory, output)
            self.assertEqual(output.read_bytes(), b"version=18.1.8\nneeded=true\n")

    def test_existing_linker_does_not_need_a_build(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "bin").mkdir()
            binary = directory / "bin/lld"
            binary.touch()
            binary.chmod(0o755)
            with patch.object(macos_lld, "run", return_value="clang version 18.1.8\n"):
                macos_lld.inspect(directory, directory / "output")
            self.assertIn(b"needed=false\n", (directory / "output").read_bytes())

    def test_system_libraries_are_relocatable(self):
        dependencies = "ld64.lld:\n\t/usr/lib/libc++.1.dylib (compatibility version 1.0.0)\n"
        with patch.object(macos_lld, "run", side_effect=["LLD 18.1.8", dependencies]):
            macos_lld.check_binary(Path("ld64.lld"), "18.1.8")

    def test_build_machine_dependencies_are_rejected(self):
        for dependency in ("@rpath/libLLVM.dylib", "/opt/homebrew/lib/libzstd.dylib", "/usr/local/lib/libz.dylib"):
            with self.subTest(dependency=dependency):
                with patch.object(macos_lld, "run", side_effect=["LLD 18.1.8", "ld64.lld:\n\t" + dependency]):
                    with self.assertRaisesRegex(ValueError, "non-system dependency"):
                        macos_lld.check_binary(Path("ld64.lld"), "18.1.8")

    def test_mismatched_binary_version_is_rejected(self):
        with patch.object(macos_lld, "run", return_value="LLD 18.1.7"):
            with self.assertRaisesRegex(ValueError, "Expected LLD 18.1.8"):
                macos_lld.check_binary(Path("ld64.lld"), "18.1.8")

    def test_build_uses_system_compiler_and_static_llvm(self):
        with patch.object(macos_lld, "run", side_effect=["/Xcode/clang\n", "/Xcode/clang++\n", "/Xcode/SDK\n"]):
            with patch.object(macos_lld.shutil, "which", return_value="/usr/bin/ninja"):
                args = macos_lld.configure(Path("source"), Path("build"))
        self.assertIn("-DCMAKE_CXX_COMPILER=/Xcode/clang++", args)
        self.assertIn("-DLLVM_LINK_LLVM_DYLIB=OFF", args)
        self.assertIn("-DBUILD_SHARED_LIBS=OFF", args)
        self.assertIn("-DLLVM_ENABLE_PROJECTS=lld", args)
        self.assertIn("-DLLVM_ENABLE_ZSTD=OFF", args)

    def test_checked_cache_is_copied_and_wrong_host_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "cache"
            cache.mkdir()
            (root / "llvm/bin").mkdir(parents=True)
            binary = cache / "ld64.lld"
            binary.write_bytes(b"test linker")
            metadata = dict(version="18.1.8", arch="x86_64", deployment="11.0",
                            binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
            (cache / "build.json").write_text(json.dumps(metadata))
            with patch.object(macos_lld.platform, "machine", return_value="arm64"):
                with self.assertRaisesRegex(ValueError, "host architecture"):
                    macos_lld.install(root / "llvm", cache, "18.1.8")
            with patch.object(macos_lld.platform, "machine", return_value="x86_64"):
                with patch.object(macos_lld, "check_binary") as check:
                    macos_lld.install(root / "llvm", cache, "18.1.8")
                    check.assert_called_once()
            self.assertEqual((root / "llvm/bin/ld64.lld").read_bytes(), b"test linker")

    def test_modified_cached_binary_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            (cache / "ld64.lld").write_bytes(b"modified")
            (cache / "build.json").write_text(json.dumps(dict(version="18.1.8", arch="x86_64",
                deployment="11.0", binary_sha256="0" * 64)))
            with patch.object(macos_lld.platform, "machine", return_value="x86_64"):
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    macos_lld.install(cache, cache, "18.1.8")

    def test_cache_save_follows_actual_link_probe(self):
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        build = workflow.index('[macOS] Build the missing LLD')
        install = workflow.index('[macOS] Add matching LLD')
        probe = workflow.index('[macOS] Configure and check')
        save = workflow.index('[macOS] Cache the checked LLD')
        self.assertLess(build, install)
        self.assertLess(install, probe)
        self.assertLess(probe, save)
        self.assertIn("hashFiles('.github/scripts/macos-lld.py')", workflow)


class BootstrapWorkspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="white-bootstrap-space-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.shared = self.root / "release_pkg/tools"
        self.shared.mkdir(parents=True)
        (self.shared / "sentinel").write_text("shared toolchain")

    def generation(self, name):
        directory = self.root / name
        (directory / "bin").mkdir(parents=True)
        (directory / "bin/wlc").write_text("test compiler")
        return directory

    def test_generations_share_tools_but_keep_their_own_std(self):
        first = self.generation("build_1234567")
        second = self.generation("build_2345678")
        for directory in (first, second):
            workspace.attach(self.root, directory)
            (directory / "std").mkdir()
            (directory / "std/type.wl").write_text(directory.name)
        workspace.attach(self.root, second)
        self.assertEqual((first / "tools").resolve(), self.shared.resolve())
        self.assertEqual((second / "tools").resolve(), self.shared.resolve())
        self.assertNotEqual((first / "std/type.wl").read_text(), (second / "std/type.wl").read_text())

    def test_retiring_a_generation_keeps_active_tools_and_snapshot(self):
        first = self.generation("build_1234567")
        second = self.generation("build_2345678")
        workspace.attach(self.root, first)
        workspace.attach(self.root, second)
        snapshots = self.root / "Output_Snapshots"
        snapshots.mkdir()
        (snapshots / "first.tar.gz").write_bytes(b"completed snapshot")
        workspace.retire(self.root, first, second)
        self.assertFalse(first.exists())
        self.assertEqual((second / "tools/sentinel").read_text(), "shared toolchain")
        self.assertTrue((snapshots / "first.tar.gz").exists())

    def test_seed_tools_are_replaced_without_changing_shared_files(self):
        seed = self.generation("boot_env")
        (seed / "tools").mkdir()
        (seed / "tools/old-tool").write_text("old")
        workspace.attach(self.root, seed)
        self.assertFalse((seed / "tools/old-tool").exists())
        self.assertEqual((seed / "tools/sentinel").read_text(), "shared toolchain")

    def test_retirement_requires_a_replacement_compiler(self):
        first = self.generation("build_1234567")
        empty = self.root / "build_2345678"
        empty.mkdir()
        with self.assertRaisesRegex(ValueError, "no compiler"):
            workspace.retire(self.root, first, empty)
        self.assertTrue(first.exists())

    def test_refuses_active_and_protected_directories(self):
        active = self.generation("build_1234567")
        for old in (active, self.root, self.root / "release_pkg", self.root / "source_repo", self.root.parent / "build_1234567"):
            with self.subTest(old=old), self.assertRaises(ValueError):
                workspace.retire(self.root, old, active)
        self.assertTrue((self.shared / "sentinel").exists())

    def test_refuses_an_unrelated_tools_link(self):
        first = self.generation("build_1234567")
        second = self.generation("build_2345678")
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "sentinel").write_text("keep")
        if os.name == "nt":
            subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(first / "tools"), str(unrelated)], check=True)
        else:
            (first / "tools").symlink_to(unrelated, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "another directory"):
            workspace.attach(self.root, first)
        with self.assertRaisesRegex(ValueError, "unexpected tools link"):
            workspace.retire(self.root, first, second)
        self.assertEqual((unrelated / "sentinel").read_text(), "keep")

    def test_many_hops_keep_only_the_active_generation(self):
        old = self.generation("boot_env")
        for number in range(8):
            active = self.generation(f"build_{number:07x}")
            workspace.attach(self.root, active)
            workspace.retire(self.root, old, active)
            self.assertEqual(len(list(self.root.glob("build_*"))), 1)
            self.assertEqual((active / "tools/sentinel").read_text(), "shared toolchain")
            old = active

    def test_low_space_stops_before_the_runner_loses_its_logs(self):
        with patch.object(workspace.shutil, "disk_usage", return_value=SimpleNamespace(free=1024, total=2**30)):
            with self.assertRaisesRegex(ValueError, "Less than 2048 MiB"):
                workspace.report(self.root, 2048)

    def test_both_bootstrap_loops_share_and_retire(self):
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        self.assertNotIn("cp -r ../release_pkg/tools ../build_", workflow)
        self.assertEqual(workflow.count('bootstrap-workspace.py" retire'), 2)
        self.assertEqual(workflow.count('bootstrap-workspace.py" attach'), 2)
        self.assertEqual(workflow.count('bootstrap-workspace.py" report --root "$GITHUB_WORKSPACE" --minimum-free-mib 2048'), 2)


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="white-ci-diagnostic-")
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.validation = machine.Validation(SimpleNamespace(source=root, wlc=root / "wlc",
            artifacts=root / "logs", std_root=root, clang=root / "clang", levels=["-O0"], linker=None))
        self.source = root / "test.wl"
        self.source.write_text('// Expected Error: "RuntimeError: bounds"\n', encoding="utf-8")
        (self.validation.out / ("machine-diagnostic" + self.validation.suffix)).touch()

    def diagnostic(self, outputs):
        def command(args, *unused):
            status, text = outputs.pop(0)
            if status == 0:
                Path(args[-1]).touch()
            return status, text
        with patch.object(self.validation, "command", side_effect=command):
            self.validation.diagnostic(self.source, "-O0")

    def test_runtime_error_after_successful_compile_is_expected(self):
        self.diagnostic([(0, "Build success"), (1, "RuntimeError: bounds")])

    def test_compile_error_can_match_the_expectation(self):
        self.source.write_text('// Expected Error: "TypeError: bad"\n', encoding="utf-8")
        self.diagnostic([(1, "TypeError: bad")])
        with self.assertRaises(AssertionError):
            self.diagnostic([(1, "InternalCompilerError: TypeError: bad")])
        with self.assertRaises(AssertionError):
            self.diagnostic([(0, "Build success"), (1, "TypeError: bad")])

    def test_runtime_error_requires_a_successful_compile(self):
        with self.assertRaises(AssertionError):
            self.diagnostic([(1, "RuntimeError: bounds")])

    def test_metadata_accepts_trailing_whitespace(self):
        self.source.write_text('// Expected Error: "RuntimeError: bounds" \t\n', encoding="utf-8")
        self.diagnostic([(0, "Build success"), (1, "RuntimeError: bounds")])

    def test_dict_key_can_fail_during_lowering_or_at_runtime(self):
        error = "fatal: Dict key is not hashable"
        self.source.write_text(f'// Expected Error: "{error}"\n', encoding="utf-8")
        self.diagnostic([(1, "TypeError: " + error)])
        self.diagnostic([(0, "Build success"), (1, error)])
        with self.assertRaises(AssertionError):
            self.diagnostic([(1, "Error: " + error)])
        with self.assertRaises(AssertionError):
            self.diagnostic([(124, "TypeError: " + error)])

    def test_runtime_failure_rejects_crashes_and_timeouts(self):
        self.source.write_text('// Expected Error: "fatal: bounds"\n', encoding="utf-8")
        self.diagnostic([(0, "Build success"), (1, "fatal: bounds")])
        for code in (-11, 124, 137):
            with self.subTest(code=code), self.assertRaises(AssertionError):
                self.diagnostic([(0, "Build success"), (code, "fatal: bounds")])

    def test_timeout_with_expected_text_still_fails(self):
        with self.assertRaises(AssertionError):
            self.diagnostic([(124, "RuntimeError: bounds")])

    def test_unexpected_success_fails(self):
        with self.assertRaises(AssertionError):
            self.diagnostic([(0, "Build success"), (0, "RuntimeError: bounds")])

    def test_missing_executable_is_not_a_successful_compile(self):
        with patch.object(self.validation, "command", return_value=(0, "Build success")):
            with self.assertRaisesRegex(AssertionError, "without an executable"):
                self.validation.diagnostic(self.source, "-O0")


class NativeBootstrap(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = root = Path(directory.name)
        (root / "std").mkdir()
        (root / "hop/std").mkdir(parents=True)
        (root / "tests/diagnostics/failures").mkdir(parents=True)
        (root / "tests/good.wl").touch()
        (root / "tests/diagnostics/failures/bad.wl").touch()
        (root / "seed").touch()
        self.args = SimpleNamespace(source=root, wlc=root / "seed", artifacts=root / "logs",
                                    std_root=None, clang=None, levels=["-O2"], linker="white",
                                    native_only=True, bootstrap_source=[root / "hop"])

    def test_only_seed_binary_is_extracted(self):
        with zipfile.ZipFile(self.root / "seed.zip", "w") as archive:
            archive.writestr("bin/wlc.exe", b"windows")
            archive.writestr("tools/llvm/bin/clang.exe", b"unused")
        with zipfile.ZipFile(self.root / "legacy.zip", "w") as archive:
            archive.writestr(r"bin\wlc.exe", b"windows")
        with tarfile.open(self.root / "seed.tar.gz", "w:gz") as archive:
            for name in ("./tools/llvm/bin/clang", "./bin/wlc"):
                member = tarfile.TarInfo(name)
                member.size = len(name)
                archive.addfile(member, io.BytesIO(name.encode()))
        for archive, name, data in [("seed.zip", "wlc.exe", b"windows"), ("legacy.zip", "wlc.exe", b"windows"),
                                    ("seed.tar.gz", "wlc", b"./bin/wlc")]:
            directory = self.root / (archive + "-seed")
            result = machine.extract_seed(self.root / archive, directory)
            self.assertEqual(list(directory.iterdir()), [directory / name])
            self.assertEqual(result.read_bytes(), data)

    def test_native_bootstrap_runs_tests_only_with_generation_three(self):
        validation = machine.Validation(self.args)
        compilers = []
        tested = []
        def build(args, *unused, **kwargs):
            if "--version" in args:
                self.assertNotIn("--verbose", args)
                return "wlc"
            if args[0] == "/usr/bin/codesign":
                return ""
            self.assertIn("--backend=machine", args)
            if "-c" not in args:
                self.assertIn("--linker=white", args)
                compilers.append(args[0])
            if "cwd" in kwargs:
                self.assertEqual(kwargs["env"]["WL_PATH"], str(self.root / "hop"))
            args[-1].write_bytes(b"first" if args[-1].parent.name == "machine-gen1" else b"stable")
        def test(*args):
            tested.append(validation.compiler)
        with patch.object(machine, "check_object"), patch.object(validation, "required", side_effect=build), \
                patch.object(validation, "smoke", test), patch.object(validation, "positive", test), \
                patch.object(validation, "diagnostic", test), patch.object(validation, "ffi") as ffi:
            self.assertEqual(validation.run(), 0)
            ffi.assert_not_called()
        images = [validation.out / f"machine-gen{i}" / ("wlc" + validation.suffix) for i in (1, 2, 3)]
        self.assertEqual(compilers, [self.args.wlc, validation.out / ("bootstrap-1" + validation.suffix), *images[:2]])
        self.assertEqual(tested, [images[2]] * 3)
        self.assertEqual(validation.env["WL_PATH"], str(self.root))
        self.assertNotIn("LD_LIBRARY_PATH", validation.env)
        self.assertFalse(Path(validation.env["PATH"]).exists())

    def test_default_builds_omit_toolchain_flags_and_still_require_white(self):
        self.args.test_defaults = True
        validation = machine.Validation(self.args)
        source = self.root / "tests/good.wl"
        bad = self.root / "tests/diagnostics/failures/bad.wl"
        bad.write_text('// Expected Error: "unknown variable"\n', encoding="utf-8")
        with patch.object(validation, "required", return_value="PASS:") as run, \
                patch.object(validation, "command", return_value=(1, "TypeError: unknown variable")) as diagnose:
            validation.positive(source, "-O2")
            validation.diagnostic(bad, "-Oz")
            for args in (run.call_args_list[0].args[0], diagnose.call_args.args[0]):
                self.assertFalse(any(str(arg).startswith(("--backend", "--linker")) for arg in args))

        trace = b"backend: machine\nlinker: white\nLowered source through the machine backend\n"
        for text in (trace, trace.replace(b"white", b"clang"), trace + b"Program: clang"):
            result = SimpleNamespace(returncode=0, stdout=text)
            with patch.object(machine.subprocess, "run", return_value=result) as invoke:
                args = [validation.compiler, source, "-o", self.root / "test"]
                if text == trace:
                    validation.command(args)
                    self.assertIn("--verbose", invoke.call_args.args[0])
                else:
                    with self.assertRaises(AssertionError):
                        validation.command(args)

    def test_failed_native_bootstrap_never_tests_the_seed(self):
        validation = machine.Validation(self.args)
        with patch.object(validation, "smoke") as smoke, \
                patch.object(validation, "bootstrap_to_target", side_effect=RuntimeError("intermediate compiler failed")):
            self.assertEqual(validation.run(), 1)
            self.assertEqual(validation.boot_status, "failed")
            smoke.assert_not_called()

    def test_native_commands_require_machine_trace_and_reject_external_tools(self):
        validation = machine.Validation(self.args)
        for trace in (b"", b"Lowered source through the machine backend\nProgram: /usr/bin/xcrun"):
            with patch.object(machine.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=trace)):
                with self.assertRaises(AssertionError):
                    validation.command([validation.compiler, "x.wl", "--backend=machine", "--linker=white"])
        (self.root / "tools/llvm").mkdir(parents=True)
        with self.assertRaises(AssertionError):
            validation.run()

    def test_interop_keeps_ffi_and_drivers_without_repeating_the_suite(self):
        self.args.native_only = False
        self.args.interop_only = self.args.drivers = True
        self.args.bootstrap_source = []
        self.args.clang = self.root / "clang"
        self.args.clang.touch()
        validation = machine.Validation(self.args)
        with patch.object(validation, "required", return_value="wlc"), patch.object(validation, "smoke"), \
                patch.object(validation, "self_build"), patch.object(validation, "positive") as positive, \
                patch.object(validation, "diagnostic") as diagnostic, patch.object(validation, "ffi") as ffi, \
                patch.object(validation, "driver_tests") as drivers:
            self.assertEqual(validation.run(), 0)
            positive.assert_not_called()
            diagnostic.assert_not_called()
            drivers.assert_called_once()
            ffi.assert_called_once_with("-O2")

    def test_reference_build_and_tests_use_llvm_only_when_requested(self):
        bash = bash_program()
        if not bash:
            self.skipTest("Bash is required to exercise the reference build")
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("contains(needs.prepare-release.outputs.native_matrix, matrix.os_name) && "
                      "'--backend=llvm --linker=clang' || ''", workflow)
        scripts = re.findall(r'          read -r -a llvm_flags <<< "\$LLVM_FLAGS"\n'
                             r'          run_bootstrap_attempt\(\) \{.*?\n          \}', workflow, re.S)
        self.assertEqual(len(scripts), 2)
        for step in ("Run language, integration, and end-to-end tests", "Run diagnostic tests", "Run FFI tests"):
            body = workflow.split("      - name: " + step + "\n", 1)[1].split("      - name:", 1)[0]
            calls = [line for line in body.splitlines() if '"$WLC" ' in line]
            self.assertTrue(calls)
            self.assertTrue(all('"${llvm_flags[@]}"' in line for line in calls))
        for body in scripts:
            for flags in ("", "--backend=llvm --linker=clang"):
                script = 'python() { printf "%s\\n" "$@"; }\n' + body + '\nrun_bootstrap_attempt wlc src/wlc.wl -Oz\n'
                result = subprocess.run([bash, "-es"], input=script, capture_output=True, text=True, check=True,
                                        env=dict(os.environ, LLVM_FLAGS=flags, GITHUB_WORKSPACE=str(self.root)))
                self.assertEqual(result.stdout.splitlines()[2:], ["wlc", "src/wlc.wl", "-Oz", *flags.split()])


class ReleaseCompiler(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.source = root / "source"
        self.package = root / "package"
        (self.source / "src").mkdir(parents=True)
        (self.package / "bin").mkdir(parents=True)
        (self.package / "tools/llvm/bin").mkdir(parents=True)
        (self.package / "std").mkdir()
        (self.package / "std/sys.wl").write_bytes(b"packaged std")
        self.commit = "a" * 40
        self.version = "0.3.8-alpha4"
        self.date = "2026-12-31"
        self.original = '\n'.join(f'const {key} : String = "unknown";'
                                  for key in ("VERSION", "REVISION", "COMMIT_DATE"))
        (self.source / "src/wlc.wl").write_text(self.original, encoding="utf-8")
        self.builds = []

    def build(self, platform, *, mismatch=False, wrong_version=False):
        target = native_compiler.TARGETS[platform]
        self.compiler = self.package / "bin" / ("wlc.exe" if platform == "windows-x64" else "wlc")
        self.compiler.write_bytes(b"llvm")

        def command(validation, args, *_):
            if args[0] == "/usr/bin/codesign" or "--version" in args:
                return ""
            if "-vV" in args:
                self.assertEqual(args[0].parent.name, "machine-gen3")
                version = "devel" if wrong_version else self.version
                return f"release: {version}\ncommit-hash: {self.commit}\ncommit-date: {self.date}\nhost: {target}"
            if "-c" in args:
                args[-1].write_bytes(b"object")
                return ""
            self.builds.append(args)
            self.assertIn("--backend=machine", args)
            self.assertIn("--linker=white", args)
            self.assertEqual(Path("wlc.rc").resolve() in args, platform == "windows-x64")
            work = Path(validation.env["WL_PATH"])
            self.assertFalse((work / "tools").exists())
            self.assertFalse(Path(validation.env["PATH"]).exists())
            self.assertEqual((work / "std/sys.wl").read_bytes(), b"packaged std")
            stamped = (work / "src/wlc.wl").read_text(encoding="utf-8")
            for value in (self.version, self.commit, self.date):
                self.assertIn(f'= "{value}";', stamped)
            args[-1].write_bytes(b"different" if mismatch and len(self.builds) == 3 else b"native")

        native = native_compiler.machine
        with patch.object(native, "host_target", return_value=target), patch.object(native, "check_object"), \
                patch.object(native.Validation, "required", command), \
                patch.object(native_compiler.subprocess, "check_output", return_value=f"{self.commit}\n{self.date}\n"):
            native_compiler.build(self.source, self.package, platform, self.version, self.commit)

    def test_package_gets_the_stamped_third_generation_on_every_native_host(self):
        for platform in native_compiler.TARGETS:
            with self.subTest(platform=platform):
                self.builds.clear()
                self.build(platform)
                self.assertEqual(self.compiler.read_bytes(), b"native")
                self.assertEqual([args[0] for args in self.builds], [self.compiler, *[args[-1] for args in self.builds[:2]]])
                self.assertEqual((self.source / "src/wlc.wl").read_text(encoding="utf-8"), self.original)

    def test_failed_fixed_point_or_wrong_identity_preserves_reference_compiler(self):
        with self.assertRaisesRegex(AssertionError, "executables differ"):
            self.build("linux-x64", mismatch=True)
        self.assertEqual(self.compiler.read_bytes(), b"llvm")
        with self.assertRaisesRegex(ValueError, "compiler identity"):
            self.build("macos-arm64", wrong_version=True)
        self.assertEqual(self.compiler.read_bytes(), b"llvm")

    def test_native_packaging_runs_after_checkpoint_restore_or_save_and_before_snapshots(self):
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        step = "      - name: Bootstrap the release compiler with White"
        self.assertLess(workflow.index("      - name: Store compiler checkpoint"), workflow.index(step))
        self.assertLess(workflow.index(step), workflow.index("      - name: Keep the final compiler as a repair seed"))
        body = workflow.split(step, 1)[1].split("      - name:", 1)[0]
        gate = "if: env.LLVM_FLAGS != '' && env.NATIVE_DEFAULTS == 'true'"
        self.assertEqual(body.strip().splitlines()[0], gate)
        self.assertIn("build-native-compiler.py --source source_repo --package release_pkg", body)
        self.assertIn('--version "$VERSION_NO_V" --commit "$TARGET_COMMIT"', body)
        check = "      - name: Build without LLVM from the final archive"
        self.assertLess(workflow.index("      - name: Prepare Final Versioned Names"), workflow.index(check))
        self.assertLess(workflow.index(check), workflow.index("      - name: Record verified platform assets"))
        body = workflow.split(check, 1)[1].split("      - name:", 1)[0]
        self.assertEqual(body.strip().splitlines()[0], gate)
        self.assertIn('validate-default-package.py --archive "$archive"', body)
        self.assertIn('python .github/scripts/test_default_package.py -v', workflow)


class MachineSmoke(unittest.TestCase):
    def smoke(self, arch, elf_machine, linker, trace=""):
        with tempfile.TemporaryDirectory(prefix="white-ci-machine-") as temporary:
            root = Path(temporary)
            validation = machine.Validation(SimpleNamespace(source=root, wlc=root / "wlc",
                artifacts=root / "logs", std_root=root, clang=root / "clang", levels=["-O0"], linker=linker))
            calls = []

            def command(args, *unused):
                calls.append(args)
                if "-c" in args:
                    header = bytearray(64)
                    header[:6] = b"\x7fELF\x02\x01"
                    header[18:20] = elf_machine.to_bytes(2, "little")
                    args[-1].write_bytes(header)
                    return 0, "Lowered source through the machine backend"
                if "--emit-wir" in args:
                    args[-1].write_text("func @main()", encoding="utf-8")
                    return 0, ""
                if "-S" in args:
                    return 1, "does not support -S"
                if "--linker=white" in args:
                    self.assertIn("--verbose", args)
                    return 0, "Lowered source through the machine backend\n" + trace
                return 0, "PASS:"

            with patch.object(machine.os, "name", "posix"), patch.object(machine.sys, "platform", "linux"), \
                    patch.object(machine.platform, "machine", return_value=arch):
                with patch.object(validation, "command", side_effect=command):
                    validation.smoke("-O0")
            return [args for args in calls if args[0] == validation.compiler
                    and any(str(arg).startswith("--linker=") for arg in args)]

    def test_arm64_checks_elf_machine_and_links_only_program(self):
        calls = self.smoke("aarch64", 183, "white")
        self.assertEqual(len(calls), 1)
        self.assertIn("--linker=white", calls[0])
        self.assertNotIn("-c", calls[0])
        self.assertNotIn("--emit-wir", calls[0])
        self.assertNotIn("-S", calls[0])
        with self.assertRaises(AssertionError):
            self.smoke("aarch64", 62, "white")

    def test_x64_selects_clang_explicitly_for_comparison(self):
        calls = self.smoke("x86_64", 62, None)
        self.assertEqual(len(calls), 1)
        self.assertIn("--linker=clang", calls[0])
        with self.assertRaises(AssertionError):
            self.smoke("x86_64", 183, None)

    def test_white_smoke_rejects_external_linker(self):
        self.assertEqual(len(self.smoke("x86_64", 62, "white")), 1)
        with self.assertRaisesRegex(AssertionError, "Program: clang"):
            self.smoke("x86_64", 62, "white", "Program: clang")

    def test_apple_silicon_header(self):
        with patch.object(machine.sys, "platform", "darwin"), patch.object(machine.platform, "machine", return_value="arm64"):
            self.assertEqual(machine.host_target(), "arm64-apple-darwin")
            header = bytes.fromhex("cffaedfe 0c000001 00000000 01000000") + bytes(16)
            machine.check_object(header)
            for bad in (header[:16], header[:4] + bytes(4) + header[8:], header[:12] + bytes(20)):
                with self.assertRaises(AssertionError):
                    machine.check_object(bad)
        with patch.object(machine.sys, "platform", "darwin"), patch.object(machine.platform, "machine", return_value="x86_64"):
            with self.assertRaises(RuntimeError):
                machine.host_target()

    def validation(self):
        temporary = tempfile.TemporaryDirectory(prefix="white-machine-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        return machine.Validation(SimpleNamespace(source=root, wlc=root / "wlc", artifacts=root / "logs",
            std_root=root, clang=root / "clang", levels=["-O0"], linker="white"))

    def test_bootstrap_rejects_image_and_object_drift_and_checks_signatures(self):
        validation = self.validation()
        for drift in ("object", "image", None):
            verified = []

            def build(args, *unused):
                if "-o" in args:
                    path = args[-1]
                    if "-c" in args:
                        data = bytes.fromhex("cffaedfe 0c000001 00000000 01000000") + bytes(16)
                        path.write_bytes(data + (b"x" if drift == "object" and "gen2" in path.name else b""))
                    else:
                        path.write_bytes(b"x" if drift == "image" and "gen2" in path.parent.name else b"wlc")
                elif args[0] == "/usr/bin/codesign":
                    self.assertEqual(args[1:3], ["--verify", "--strict"])
                    verified.append(args[-1].parent.name)

            with patch.object(machine.sys, "platform", "darwin"), patch.object(validation, "required", side_effect=build):
                if drift:
                    with self.assertRaisesRegex(AssertionError, "differ"):
                        validation.self_build()
                    self.assertEqual(validation.boot_status, "failed")
                else:
                    validation.self_build()
                    self.assertEqual(verified, ["machine-gen1", "machine-gen2"])

    def test_driver_report_must_be_fresh_complete_and_native(self):
        validation = self.validation()
        runner = validation.source / "tests/linker/run_drivers.py"
        runner.parent.mkdir(parents=True)
        runner.touch()
        log = validation.out / "drivers.json"
        report = dict(target="arm64-apple-darwin", passed=["native_aggregate_driver", "macho_driver"], failed=[])
        log.write_text(json.dumps(report), encoding="utf-8")
        with patch.object(machine, "host_target", return_value=report["target"]):
            with patch.object(validation, "required"), self.assertRaises(FileNotFoundError):
                validation.driver_tests()
            for changes in (dict(passed=[]), dict(passed=["macho_driver"]), dict(failed=["other"]),
                            dict(target="x86_64-unknown-linux-gnu"), {}):
                def run(args, timeout):
                    self.assertEqual(args[-1], log)
                    log.write_text(json.dumps(dict(report, **changes)), encoding="utf-8")

                with patch.object(validation, "required", side_effect=run):
                    if changes:
                        with self.assertRaises(AssertionError):
                            validation.driver_tests()
                    else:
                        validation.driver_tests()

    def test_standalone_machine_workflow(self):
        workflow = (SCRIPTS.parent / "workflows/wir-validation.yml").read_text(encoding="utf-8")
        matrix = workflow.split("if [ \"$BACKEND\" = machine ]; then", 1)[1].split("fi\n", 1)[0]
        for target in ("windows-x64", "linux-x64", "linux-arm64", "macos-arm64"):
            self.assertIn(f'.platform == "{target}"', matrix)
        step = workflow.split("- name: Validate native machine output and self-bootstrap", 1)[1].split("- name:", 1)[0]
        self.assertIn("source_repo/tests/linker/run_drivers.py", step)
        self.assertIn("flags+=(--linker white --drivers)", step)
        self.assertIn("SDKROOT=$(xcrun --sdk macosx --show-sdk-path)", step)
        self.assertIn("export SDKROOT", step)
        self.assertIn('--levels O0 O2 Oz "${flags[@]}"', step)

    def test_release_step_validates_both_x64_linkers_and_white_on_arm64(self):
        bash = bash_program()
        if not bash:
            self.skipTest("Bash is required to run the workflow step")
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        step = workflow.split("- name: Compare packaged linkers and test C interop\n", 1)[1]
        step, logs = step.split("- name: Store machine validation logs\n", 1)
        for target in ("windows-x64", "linux-x64", "linux-arm64", "macos-arm64"):
            self.assertIn(f"matrix.os_name == '{target}'", step.split("run: |", 1)[0])
            self.assertIn(f"matrix.os_name == '{target}'", logs.split("uses:", 1)[0])
        self.assertIn("machine-validation/*/*.json", logs)
        script = textwrap.dedent(step.split("run: |\n", 1)[1])
        script = '''xcrun() {
            [[ "$*" == "--sdk macosx --show-sdk-path" ]] || return 1
            echo "/Xcode/SDK with spaces"
        }
        python() {
            if [[ "$MACHINE_PLATFORM" == macos-arm64 ]]; then
                env | grep -Fxq "SDKROOT=/Xcode/SDK with spaces" || return 1
            fi
            echo "$*"
        }
        ''' + script

        with tempfile.TemporaryDirectory(prefix="white-ci-machine-step-") as temporary:
            root = Path(temporary)
            tools = root / "release_pkg/tools/llvm/bin"
            tools.mkdir(parents=True)
            (tools / "ld.lld.exe").write_bytes(b"lld")
            (tools / "clang.exe").write_bytes(b"clang")
            legacy = root / "source_repo/src/compiler/machine/pipeline.wl"
            legacy.parent.mkdir(parents=True)
            legacy.touch()
            drivers = {"linux-arm64": "elf/aarch64_startup.wl", "macos-arm64": "macho/driver.wl",
                       "linux-x64": "elf/driver.wl", "windows-x64": "driver.wl"}
            for target, path in drivers.items():
                driver = root / "source_repo/src/linker" / path
                driver.parent.mkdir(parents=True, exist_ok=True)
                for operation, available in (("validate", False), ("", False), ("repair", False),
                                             ("repair", True), ("validate", True)):
                    with self.subTest(target=target, operation=operation, available=available):
                        if available:
                            driver.touch()
                        else:
                            driver.unlink(missing_ok=True)
                        result = subprocess.run([bash, "-s"], input=script, cwd=root, text=True,
                            env=dict(os.environ, MACHINE_PLATFORM=target, OPERATION=operation,
                                     LLVM_FLAGS="" if operation == "repair" else "--backend=llvm --linker=clang"),
                            capture_output=True, check=True)
                        calls = [line.split("--artifacts ")[1] for line in result.stdout.splitlines()
                                 if "--artifacts " in line]
                        expected = []
                        if target in ("windows-x64", "linux-x64"):
                            expected.append("machine-validation/clang --levels O0 O2 Oz")
                        if operation != "repair" or available:
                            suffix = ""
                            if operation != "repair":
                                if target == "windows-x64":
                                    suffix += " --clang source_repo/tools/llvm/bin/clang.exe"
                                    self.assertEqual((root / "source_repo/tools/llvm/bin/lld-link.exe").read_bytes(), b"lld")
                                    self.assertFalse((tools / "lld-link.exe").exists())
                                suffix += " --drivers --interop-only"
                            expected.append("machine-validation/white --levels O0 O2 Oz --linker white" + suffix)
                        self.assertEqual(calls, expected)


class CompilerCheckpoint(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="white-checkpoint-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.package = self.root / "package"
        self.cache = self.root / "cache"
        (self.package / "bin").mkdir(parents=True)
        (self.package / "std/builtin").mkdir(parents=True)
        (self.package / "tools").mkdir()
        (self.package / "bin/wlc").write_bytes(b"compiler")
        (self.package / "std/builtin/_pkg.wl").write_bytes(b"library")
        (self.package / "tools/keep").write_bytes(b"checked toolchain")
        self.identity = checkpoint.identity("1" * 40, "linux-x64", "v0.3.8-alpha1")

    def save(self):
        checkpoint.save(self.package, self.cache, self.identity)

    def test_round_trip_excludes_the_toolchain(self):
        self.save()
        restored = self.root / "restored"
        checkpoint.restore(restored, self.cache, self.identity)
        self.assertEqual((restored / "bin/wlc").read_bytes(), b"compiler")
        self.assertFalse((restored / "tools").exists())
        self.assertFalse((self.cache / "tools").exists())

    def test_different_source_platform_or_version_cannot_be_reused(self):
        self.save()
        for key in ("commit", "platform", "version"):
            with self.assertRaisesRegex(ValueError, "does not match"):
                checkpoint.restore(self.package, self.cache, dict(self.identity, **{key: "different"}))

    def test_changed_binary_is_rejected_before_copying(self):
        self.save()
        (self.cache / "bin/wlc").write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            checkpoint.restore(self.root / "restored", self.cache, self.identity)
        self.assertFalse((self.root / "restored").exists())

    def test_missing_or_extra_library_is_rejected(self):
        self.save()
        (self.cache / "std/extra.wl").touch()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            checkpoint.restore(self.package, self.cache, self.identity)

    def test_path_traversal_is_rejected(self):
        self.save()
        manifest = self.cache / "build.json"
        metadata = json.loads(manifest.read_text())
        metadata["files"]["bin/../../outside"] = "0" * 64
        manifest.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(ValueError, "Invalid checkpoint path"):
            checkpoint.restore(self.package, self.cache, self.identity)

    def test_existing_checkpoint_is_not_overwritten(self):
        self.save()
        with self.assertRaisesRegex(ValueError, "overwrite"):
            self.save()

    def test_incomplete_package_is_not_saved(self):
        (self.package / "bin/wlc").unlink()
        with self.assertRaisesRegex(ValueError, "no compiler"):
            self.save()
        self.assertFalse(self.cache.exists())

    def test_checkpoint_is_saved_before_ffi_and_positive_tests(self):
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        saved = workflow.index('      - name: Cache the completed compiler')
        self.assertLess(saved, workflow.index('      - name: "[Windows] Prepare C FFI host"'))
        self.assertLess(saved, workflow.index('      - name: Run language, integration'))
        self.assertEqual(workflow.count("&& steps.restore-compiler.outputs.cache-hit != 'true'"), 3)
        self.assertIn("      - name: Store bootstrap snapshots\n        if: always()", workflow)
        self.assertLess(workflow.index('      - name: "[Windows x32] Configure the target linker"'),
                        workflow.index('      - name: Restore completed compiler bootstrap'))


if __name__ == "__main__":
    unittest.main()
