import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from test_workflows import load


package = load("validate-default-package")
TRACE = "backend: machine\nlinker: white\nLowered source through the machine backend\n"
COMMIT = "a" * 40


class DefaultPackage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        (self.source / "std").mkdir(parents=True)
        (self.source / "std/sys.wl").write_bytes(b"library\n")
        ffi = self.source / "tests/integration/ffi"
        ffi.mkdir(parents=True)
        for name in ("test_lib_export.wl", "test_dll_host.wl"):
            (ffi / name).touch()

    def archive(self, windows=False, mode=0o755):
        if windows:
            path = self.root / "portable.zip"
            with zipfile.ZipFile(path, "w") as bundle:
                bundle.writestr(r"bin\wlc.exe", b"compiler")
                bundle.writestr(r"std\sys.wl", b"library\r\n")
                bundle.writestr(r"tools\llvm\bin\clang.exe", b"clang")
        else:
            path = self.root / "white.tar.gz"
            with tarfile.open(path, "w:gz") as bundle:
                for name, data in (("bin/wlc", b"compiler"), ("std/sys.wl", b"library\n"),
                                   ("tools/llvm/bin/clang", b"clang")):
                    info = tarfile.TarInfo("./" + name)
                    info.size = len(data)
                    info.mode = mode
                    bundle.addfile(info, io.BytesIO(data))
        return path

    def validate(self, platform, trace=TRACE, linker="white", output="PASS: default build"):
        windows = platform == "windows-x64"
        target = package.TARGETS[platform]
        info = f"release: test\ncommit-hash: {COMMIT}\nhost: {target}\nbackend: machine\nlinker: {linker}\n"
        check = Mock()

        def run(args, cwd, env):
            install = Path(env["WL_PATH"])
            self.assertIn(" ", install.name)
            self.assertFalse((install / "tools").exists())
            self.assertTrue((install / "std/sys.wl").is_file())
            self.assertFalse(Path(env["PATH"]).exists())
            for key in ("SDKROOT", "DYLD_LIBRARY_PATH", "CC", "LIB", "CPATH"):
                self.assertNotIn(key, env)
            if str(args[0]) == "/usr/bin/codesign":
                self.assertEqual(args[1:3], ["--verify", "--strict"])
                return ""
            if args[0].stem == "main":
                return output
            if args[0].stem == "test_dll_host":
                if platform.startswith("linux-"):
                    self.assertEqual(env["LD_LIBRARY_PATH"], str(cwd))
                return "PASS: White Language FFI calls"
            self.assertNotIn("LD_LIBRARY_PATH", env)
            self.assertEqual(args[0], install / ("bin/wlc.exe" if windows else "bin/wlc"))
            self.assertEqual(args[0].read_bytes(), b"compiler")
            self.assertFalse(any(arg.startswith(("--backend", "--linker", "--target")) for arg in args[1:]))
            if args[1] == "-vV":
                return info
            if "-c" in args:
                (cwd / ("main.obj" if windows else "main.o")).write_bytes(b"object")
            return trace

        with patch.dict(package.machine, host_target=lambda: target, check_object=check), \
             patch.object(package, "run", side_effect=run) as invoke, \
             patch.dict(os.environ, WL_PATH="old", LD_LIBRARY_PATH="old", DYLD_LIBRARY_PATH="old",
                        SDKROOT="old", CC="clang", LIB="old", CPATH="old"):
            package.validate(self.archive(windows), self.source, COMMIT, "test", platform)
        check.assert_called_once_with(b"object")
        return [call.args[0] for call in invoke.call_args_list]

    def test_default_executable_object_and_shared_library_on_each_host(self):
        for platform, library in (("windows-x64", "test_lib_export.lib"), ("macos-arm64", "libtest_lib_export.dylib"),
                                  ("linux-x64", "libtest_lib_export.so"), ("linux-arm64", "libtest_lib_export.so")):
            with self.subTest(platform=platform):
                calls = self.validate(platform)
                self.assertEqual(calls[1][1:], ["main.wl"])
                self.assertIn(["test_lib_export.wl", "--shared", "--verbose"], [args[1:] for args in calls])
                self.assertIn(["test_dll_host.wl", library, "--verbose"], [args[1:] for args in calls])
                signed = [args[-1].name for args in calls if args[0] == "/usr/bin/codesign"]
                self.assertEqual(signed, ["wlc", "main", library, "test_dll_host"] if platform == "macos-arm64" else [])

    def test_stale_library_and_non_executable_compiler_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "non-executable"):
            package.unpack(self.archive(mode=0o644), self.root / "bad", self.source, False)
        (self.source / "std/sys.wl").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "differs"):
            package.unpack(self.archive(True), self.root / "old", self.source, True)

    def test_wrong_host_or_wrong_linker_is_rejected(self):
        with patch.dict(package.machine, host_target=lambda: "other"):
            with self.assertRaisesRegex(RuntimeError, "native host"):
                package.validate(self.archive(), self.source, COMMIT, "test", "linux-arm64")
        with self.assertRaisesRegex(ValueError, "linker: white"):
            self.validate("linux-arm64", linker="clang")

    def test_external_driver_or_silent_failure_is_rejected(self):
        for trace in ("", TRACE + "Program: clang", TRACE + "Using portable LLVM: clang",
                      TRACE.replace("linker: white", "linker: clang")):
            with self.assertRaisesRegex(RuntimeError, "in-process"):
                self.validate("linux-x64", trace=trace)
        with self.assertRaisesRegex(RuntimeError, "executable"):
            self.validate("linux-x64", output="")
        failure = subprocess.CompletedProcess(["wlc"], 1, TRACE)
        with patch.object(package.subprocess, "run", return_value=failure):
            with self.assertRaises(subprocess.CalledProcessError):
                package.run(["wlc"], self.root, {})


if __name__ == "__main__":
    unittest.main()
