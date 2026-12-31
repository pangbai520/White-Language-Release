"""Exercise the released native backend without changing the default compiler build."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys


def host_target():
    arch = platform.machine().lower()
    if sys.platform == "win32" and arch in ("amd64", "x86_64"):
        return "x86_64-pc-windows-msvc"
    if sys.platform == "linux":
        if arch in ("amd64", "x86_64"):
            return "x86_64-unknown-linux-gnu"
        if arch in ("arm64", "aarch64"):
            return "aarch64-unknown-linux-gnu"
    if sys.platform == "darwin" and arch == "arm64":
        return "arm64-apple-darwin"
    raise RuntimeError(f"Unsupported machine validation host: {sys.platform} {arch}")


def check_object(data):
    if sys.platform == "darwin":
        assert len(data) >= 32 and struct.unpack_from("<4I", data) == (0xfeedfacf, 0x0100000c, 0, 1), "Expected arm64 Mach-O object"
    elif os.name == "nt":
        assert len(data) >= 20 and struct.unpack_from("<H", data)[0] == 0x8664, "Expected AMD64 COFF object"
    else:
        machine = 183 if platform.machine().lower() in ("arm64", "aarch64") else 62
        assert len(data) >= 64 and data[:6] == b"\x7fELF\x02\x01" and struct.unpack_from("<H", data, 18)[0] == machine, "Wrong ELF target"


class Validation:
    def __init__(self, args):
        self.source = args.source.resolve()
        self.compiler = args.wlc.resolve()
        self.out = args.artifacts.resolve()
        self.out.mkdir(parents=True, exist_ok=True)
        self.env = os.environ.copy()
        self.env["WL_PATH"] = str(args.std_root.resolve() if args.std_root else self.compiler.parent.parent)
        self.suffix = ".exe" if os.name == "nt" else ""
        self.clang = (args.clang or self.compiler.parent.parent / "tools/llvm/bin" / ("clang" + self.suffix)).resolve()
        self.deadline = Path(__file__).with_name("run-with-timeout.py")
        self.passed = 0
        self.failed = 0
        self.failures = []
        self.levels = args.levels
        self.linker_flags = ["--linker=" + args.linker] if args.linker else []
        self.boot_status = "not run"
        self.drivers = getattr(args, "drivers", False)
        self.hashes = {}

    def command(self, args, timeout=180, cwd=None, env=None):
        command = [str(arg) for arg in args]
        process = subprocess.run([sys.executable, str(self.deadline), str(timeout), *command],
                                 cwd=cwd or self.source, env=env or self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT)
        output = process.stdout.decode("utf-8", errors="replace")
        with (self.out / "machine.log").open("a", encoding="utf-8") as stream:
            stream.write("\nCOMMAND " + repr(command) + "\n" + output)
        return process.returncode, output

    def required(self, args, timeout=180, cwd=None, env=None):
        status, output = self.command(args, timeout, cwd, env)
        if status:
            raise RuntimeError(f"Command failed ({status}): {args}\n{output[-12000:]}")
        return output

    def check(self, name, callback):
        print("[RUNNING] " + name, flush=True)
        try:
            callback()
        except (AssertionError, RuntimeError, OSError) as error:
            self.failed += 1
            self.failures.append(name)
            print(f"[FAIL] {name}\n{error}", flush=True)
        else:
            self.passed += 1
            print("[PASS] " + name, flush=True)
        finally:
            self.summary()

    def summary(self):
        (self.out / "tests-passed").write_text(str(self.passed) + "\n", encoding="utf-8")
        (self.out / "tests-failed").write_text(str(self.failed) + "\n", encoding="utf-8")
        (self.out / "bootstrap-build-status").write_text(self.boot_status + "\n", encoding="utf-8")
        (self.out / "machine-result.json").write_text(json.dumps(dict(
            passed=self.passed, failed=self.failed, failures=self.failures, levels=self.levels,
            linker_flags=self.linker_flags,
            machine_self_build=self.boot_status, sha256=self.hashes), indent=2), encoding="utf-8")

    def smoke(self, level):
        source = self.out / "machine-probe.wl"
        source.write_text('func main() -> Int { let value = 40 + 2; print("PASS: native", value); return 0; }\n', encoding="utf-8")
        program = self.out / ("machine-probe" + self.suffix)
        obj = self.out / ("machine-probe.obj" if os.name == "nt" else "machine-probe.o")
        ir = self.out / "machine-probe.wir"
        for output in (program, obj, ir):
            output.unlink(missing_ok=True)
        output = self.required([self.compiler, source, "--backend=machine", level, "-c", "--verbose", "-o", obj])
        assert "Lowered source through the machine backend" in output, output
        check_object(obj.read_bytes())
        trace = self.required([self.compiler, source, "--backend=machine", *self.linker_flags,
                               level, "--verbose", "-o", program])
        if self.linker_flags:
            assert "Lowered source through the machine backend" in trace and "Program: " not in trace, trace
        assert "PASS:" in self.required([program], 30)
        self.required([self.compiler, source, "--backend=machine", level, "--emit-wir", "-o", ir])
        assert "func @" in ir.read_text(encoding="utf-8")
        rejected = self.out / "unsupported.s"
        rejected.unlink(missing_ok=True)
        status, output = self.command([self.compiler, source, "--backend=machine", "-S", "-o", rejected])
        assert status not in (0, 124, 137) and "does not support" in output and not rejected.exists(), output

    def self_build(self):
        self.boot_status = "failed"
        generations = []
        for i in (1, 2):
            directory = self.out / f"machine-gen{i}"
            directory.mkdir(exist_ok=True)
            generations.append(directory / ("wlc" + self.suffix))
        previous = self.compiler
        for compiler in generations:
            compiler.unlink(missing_ok=True)
            self.required([previous, "src/wlc.wl", "--backend=machine", *self.linker_flags, "-O2", "-o", compiler], 300)
            self.required([compiler, "--version"], 30)
            previous = compiler
        hashes = []
        for index, compiler in enumerate(generations, 1):
            obj = self.out / (f"self-gen{index}.obj" if os.name == "nt" else f"self-gen{index}.o")
            obj.unlink(missing_ok=True)
            self.required([compiler, "src/wlc.wl", "--backend=machine", "-O2", "-c", "-o", obj], 300)
            check_object(obj.read_bytes())
            hashes.append(hashlib.sha256(obj.read_bytes()).hexdigest())
        self.hashes["objects"] = hashes
        assert hashes[0] == hashes[1], f"Machine self-build objects differ: {hashes}"
        if self.linker_flags:
            images = [hashlib.sha256(path.read_bytes()).hexdigest() for path in generations]
            self.hashes["executables"] = images
            assert images[0] == images[1], f"White-linked self-build executables differ: {images}"
            if sys.platform == "darwin":
                for path in generations:
                    self.required(["/usr/bin/codesign", "--verify", "--strict", path], 30)
        self.boot_status = "success (two machine-built compilers emit identical self-build objects)"
        (self.out / "machine-self-sha256").write_text(hashes[0] + "\n", encoding="utf-8")

    def positive(self, source, level):
        program = self.out / ("machine-test" + self.suffix)
        program.unlink(missing_ok=True)
        self.required([self.compiler, source, "--backend=machine", *self.linker_flags, level, "-o", program])
        assert "PASS:" in self.required([program], 60), "Program returned zero without PASS marker."

    def diagnostic(self, source, level):
        declaration = re.search(r'^// Expected Error: "(.*)"[ \t]*$',
                                source.read_text(encoding="utf-8-sig"), re.MULTILINE)
        expected = declaration.group(1) if declaration else None
        assert expected, f"Missing Expected Error: {source}"
        program = self.out / ("machine-diagnostic" + self.suffix)
        program.unlink(missing_ok=True)
        status, output = self.command([self.compiler, source, "--backend=machine", *self.linker_flags, level, "-o", program])
        # An unhashable Dict key can be rejected as a type error during WIR
        # lowering. The same fatal message is emitted at run time for NaN.
        static_error = any(line.startswith("TypeError: " + expected) for line in output.splitlines())
        runtime = expected.startswith("RuntimeError:") or (expected.startswith("fatal:") and not static_error)
        assert "InternalCompilerError" not in output, output
        if runtime:
            assert status == 0, f"Expected a runtime diagnostic, compiler returned {status}: {output}"
            assert program.is_file(), "Compilation succeeded without an executable"
            status, output = self.command([program], 60)
            assert 0 < status < 124, f"Unexpected runtime status {status}: {output}"
        else:
            assert status == 1 and not program.exists(), f"Expected a compile error, got {status}: {output}"
        assert expected in output, f"Expected {expected!r}, status={status}\n{output}"

    def ffi(self, level):
        directory = self.out / ("ffi-" + level[1:])
        directory.mkdir(exist_ok=True)
        ffi_env = self.env.copy()
        if sys.platform == "linux":
            # The White host has no rpath, keep the test library ahead of LLVM's
            # shared libraries without leaking this path into later tests.
            ffi_env["LD_LIBRARY_PATH"] = str(directory) + os.pathsep + ffi_env.get("LD_LIBRARY_PATH", "")
        for name in ("test_lib_export.wl", "test_dll_host.c", "test_dll_host.wl", "test_dll_host.py"):
            shutil.copyfile(self.source / "tests/integration/ffi" / name, directory / name)
        self.required([self.compiler, "test_lib_export.wl", "--backend=machine", *self.linker_flags, level, "--shared"], cwd=directory)
        c_host = directory / ("c-host" + self.suffix)
        wl_host = directory / ("wl-host" + self.suffix)
        if os.name == "nt":
            library = directory / "test_lib_export.lib"
            assert library.is_file(), "Shared machine build did not produce its import library."
            c_args = [self.clang, "--target=x86_64-w64-windows-gnu",
                      Path(__file__).with_name("windows-ffi-host.c").resolve(), library,
                      "-nostdlib", "-lkernel32", "-Wl,--entry,mainCRTStartup", "-Wl,--subsystem,console", "-o", c_host]
        elif sys.platform == "darwin":
            library = directory / "libtest_lib_export.dylib"
            assert library.is_file()
            shutil.copyfile(library, directory / "test_lib_export.so")
            self.required(["/usr/bin/codesign", "--verify", "--strict", library], 30)
            c_args = ["/usr/bin/clang", "-arch", "arm64", "test_dll_host.c", library,
                      "-Wl,-rpath,@loader_path", "-o", c_host]
        else:
            library = directory / "libtest_lib_export.so"
            assert library.is_file()
            shutil.copyfile(library, directory / "test_lib_export.so")
            c_args = [self.clang, "test_dll_host.c", "-L.", "-ltest_lib_export", "-Wl,-rpath,$ORIGIN", "-o", c_host]
        self.required(c_args, cwd=directory)
        assert "PASS:" in self.required([c_host], 30, directory, env=ffi_env)
        assert "PASS:" in self.required([sys.executable, "test_dll_host.py"], 30, directory, env=ffi_env)
        self.required([self.compiler, "test_dll_host.wl", library, "--backend=machine", *self.linker_flags, level, "-o", wl_host], cwd=directory)
        assert "PASS:" in self.required([wl_host], 30, directory, env=ffi_env)

    def driver_tests(self):
        suite = self.source / "tests/linker/run_drivers.py"
        assert suite.is_file(), f"Missing driver suite: {suite}"
        log = self.out / "drivers.json"
        log.unlink(missing_ok=True)
        self.required([sys.executable, "-B", suite, self.compiler, "--clang", self.clang,
                       "--report", log], 3600)
        result = json.loads(log.read_text(encoding="utf-8"))
        assert result["target"] == host_target() and not result["failed"], result
        assert "native_aggregate_driver" in result["passed"] and len(result["passed"]) > 1, result

    def run(self):
        self.summary()
        if not __debug__:
            raise RuntimeError("Validation requires Python assertions")
        target = host_target()
        print("Machine target:", target, flush=True)
        assert self.compiler.is_file() and self.clang.is_file()
        version = self.required([self.compiler, "--version", "--verbose"], 30)
        print(version, flush=True)
        (self.out / "compiler-version.txt").write_text(version, encoding="utf-8")
        for level in self.levels:
            self.check("native output modes " + level, lambda: self.smoke(level))
        self.check("machine self-bootstrap fixed point", self.self_build)
        positive = [path for path in sorted((self.source / "tests").rglob("*.wl"))
                    if not any(part in ("fixtures", "ffi", "failures") for part in path.relative_to(self.source / "tests").parts)]
        diagnostics = sorted((self.source / "tests/diagnostics/failures").rglob("*.wl"))
        assert positive and diagnostics, "Missing language or diagnostic tests"
        if self.drivers:
            self.check("native ABI and linker drivers", self.driver_tests)
        for level in self.levels:
            for path in positive:
                self.check(f"{level} {path.relative_to(self.source)}", lambda: self.positive(path, level))
            for path in diagnostics:
                self.check(f"{level} diagnostic {path.name}", lambda: self.diagnostic(path, level))
            self.check("C/Python/White machine FFI " + level, lambda: self.ffi(level))
        self.summary()
        return 1 if self.failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wlc", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--std-root", type=Path)
    parser.add_argument("--clang", type=Path)
    parser.add_argument("--linker", choices=["white"], help="Use the White linker for linked test programs.")
    parser.add_argument("--drivers", action="store_true", help="Run native ABI and linker driver tests once.")
    parser.add_argument("--levels", nargs="+", choices=["O0", "O1", "O2", "O3", "Os", "Oz"], default=["O0", "O2", "Oz"])
    args = parser.parse_args()
    args.levels = ["-" + level for level in args.levels]
    validation = Validation(args)
    try:
        return validation.run()
    except (AssertionError, RuntimeError, OSError) as error:
        validation.failed += 1
        validation.failures.append("validation setup")
        validation.summary()
        print(f"[FAIL] validation setup\n{error}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
