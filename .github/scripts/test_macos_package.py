"""Regressions for Apple Silicon release archive verification on any CI host."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from test_workflows import SCRIPTS, bash_program, load


mac = load("validate-macos-package")
TRACE = "Lowered source through the machine backend\n"


class MacPackage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="white-mac-package-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source_repo"
        (self.source / "std").mkdir(parents=True)
        (self.source / "std/test.wl").write_bytes(b"test")
        self.archive = self.root / "whitelang-macos-arm64-test.tar.gz"
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, data in (("./bin/wlc", b"compiler"), ("./std/test.wl", b"test")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755
                archive.addfile(info, io.BytesIO(data))
        self.enterContext(redirect_stdout(io.StringIO()))

    def validate(self, version="test", commit="a" * 40):
        with patch.object(mac.platform, "system", return_value="Darwin"), \
             patch.object(mac.platform, "machine", return_value="arm64"), \
             patch.object(mac.runpy, "run_path", return_value={"inspect": object()}), \
             patch.object(mac, "run", return_value=f"release: test\ncommit-hash: {'a' * 40}\nhost: arm64-apple-darwin\n"), \
             patch.object(mac, "check_level") as check:
            mac.validate(self.archive, self.source, commit, version)
            return check.call_args_list

    def test_uses_only_the_extracted_compiler_and_std_at_all_levels(self):
        with patch.dict(os.environ, WL_PATH="wrong", DYLD_LIBRARY_PATH="old", SDKROOT="old"):
            calls = self.validate()
        self.assertEqual([call.args[2] for call in calls], ["-O0", "-O2", "-Oz"])
        for call in calls:
            compiler, env, _, ffi, work, _ = call.args
            self.assertEqual(compiler, work / "install/bin/wlc")
            self.assertEqual(env["WL_PATH"], str(work / "install"))
            self.assertEqual(ffi, self.source / "tests/integration/ffi")
            self.assertNotIn("DYLD_LIBRARY_PATH", env)
            self.assertNotIn("SDKROOT", env)

    def test_wrong_version_commit_or_std_fails(self):
        for kwargs in ({"version": "old"}, {"commit": "b" * 40}):
            with self.assertRaisesRegex(ValueError, "identity"):
                self.validate(**kwargs)
        (self.source / "std/test.wl").write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "standard library"):
            self.validate()

    def test_wrong_host_is_never_a_cross_build_success(self):
        with patch.object(mac.platform, "machine", return_value="x86_64"):
            with self.assertRaisesRegex(RuntimeError, "Apple Silicon"):
                mac.validate(self.archive, self.source, "", "")

    def test_white_links_require_machine_trace_and_reject_external_commands(self):
        output = self.root / "libtest.dylib"
        output.touch()
        for trace in (TRACE + "Program: /usr/bin/xcrun\n", TRACE + "Program: clang\n", ""):
            with patch.object(mac, "run", return_value=trace):
                with self.assertRaisesRegex(RuntimeError, "in-process"):
                    mac.build("wlc", {}, "-O2", "test.wl", output)
        with patch.object(mac, "run", return_value=TRACE) as run:
            mac.build("wlc", {}, "-O2", "test.wl", output)
        args, _, env = run.call_args.args
        for flag in ("--shared", "--linker=white", "--backend=machine", "--verbose", "-O2"):
            self.assertIn(flag, args)
        self.assertEqual(env["PATH"], "")

    def test_wrong_diagnostic_crash_or_false_success_fails(self):
        for code, output in ((1, "wrong"), (0, "expected"), (-9, "expected"), (124, "expected")):
            with patch.object(mac.subprocess, "run", return_value=subprocess.CompletedProcess([], code, output)):
                with self.assertRaisesRegex(RuntimeError, "Expected exit"):
                    mac.run(["wlc"], self.root, {}, error="expected")
        with patch.object(mac.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "")):
            with self.assertRaisesRegex(RuntimeError, "PASS"):
                mac.run(["host"], self.root, {}, passed=True)

    def test_verify_all_white_images_and_run_consumers_after_move(self):
        ffi = self.root / "ffi"
        ffi.mkdir()
        (ffi / "test_dll_host.py").touch()
        checked = []
        consumers = []

        def build(compiler, env, level, source, output, *args, error=None):
            if not error:
                output.touch()

        def run(args, cwd, env, *, passed=False):
            if args[0] == "/usr/bin/codesign":
                self.assertEqual(args[1:3], ["--verify", "--strict"])
                checked.append(args[-1].name)
            elif args[0] == "/usr/bin/clang":
                self.assertIn(ffi / "test_dll_host.c", args)
                args[-1].touch()
            else:
                self.assertTrue(passed)
                self.assertTrue(args[-1].is_file())
                self.assertNotEqual(args[-1].parent, cwd)
                consumers.append(args[-1].relative_to(self.root).as_posix())

        with patch.object(mac, "build", side_effect=build), patch.object(mac, "run", side_effect=run):
            mac.check_level("wlc", {}, "-Oz", ffi, self.root, lambda *args, **kwargs: None)
        self.assertCountEqual(checked, ["libbase.dylib", "libchain.dylib", "chain", "white-host"])
        self.assertFalse((self.root / "-Oz").exists())
        self.assertCountEqual(consumers, [directory + "/" + name
                              for directory in ("-Oz", "moved -Oz")
                              for name in ("chain", "white-host", "c-host", "test_dll_host.py")])

    def test_only_old_repairs_skip_the_gate_and_tee_preserves_failure(self):
        workflow = (SCRIPTS.parent / "workflows/release.yml").read_text(encoding="utf-8")
        start = workflow.index('      - name: "[macOS ARM64] Validate White linking')
        self.assertLess(workflow.index("Prepare Final Versioned Names"), start)
        self.assertLess(start, workflow.index("      - name: Store release assets"))
        step, rest = workflow[start:].split("      - name: Store macOS ARM64 package validation log", 1)
        self.assertIn("if: matrix.os_name == 'macos-arm64'", step)
        self.assertIn("if: always() && matrix.os_name == 'macos-arm64'", rest.split("uses:", 1)[0])
        bash = bash_program()
        if not bash:
            self.skipTest("Bash is required to run the workflow step")
        script = 'python() { printf "%s\n" "$@"; return 7; }\n' + textwrap.dedent(step.split("run: |\n")[1])
        for operation, supported in (("repair", False), ("validate", False), ("", False), ("repair", True)):
            if supported:
                marker = self.source / "src/linker/macho/driver.wl"
                marker.parent.mkdir(parents=True)
                marker.touch()
            env = dict(os.environ, OPERATION=operation, VERSION_NO_V="test", TARGET_COMMIT="a" * 40)
            result = subprocess.run([bash, "-s"], cwd=self.root, env=env, input=script,
                                    capture_output=True, text=True, timeout=15)
            if operation == "repair" and not supported:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("predates", result.stdout)
            else:
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertIn("Output/" + self.archive.name, result.stdout)
                self.assertIn("a" * 40, result.stdout)


if __name__ == "__main__":
    unittest.main()
