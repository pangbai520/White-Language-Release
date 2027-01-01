import argparse
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tarfile
import tempfile
import zipfile


machine = runpy.run_path(str(Path(__file__).with_name("validate-machine.py")))
TARGETS = machine["TARGETS"]


def unpack(archive, root, source, windows):
    binary = "bin/wlc.exe" if windows else "bin/wlc"
    # Clearing PATH alone would still let wlc find WL_PATH/tools/llvm.
    library = {p.relative_to(source).as_posix(): p for p in (source / "std").rglob("*.wl")}
    if not library:
        raise ValueError("Empty source standard library")
    with (zipfile.ZipFile(archive) if windows else tarfile.open(archive, "r|gz")) as package:
        for item in (package.infolist() if windows else package):
            name = (item.filename.replace("\\", "/") if windows else item.name).removeprefix("./")
            if name != binary and not (name.startswith("std/") and name.endswith(".wl")):
                continue
            if name != binary and name not in library:
                raise ValueError("Unexpected or repeated standard library file: " + name)
            if windows:
                if (item.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("Unexpected symbolic link: " + name)
                data = package.read(item)
            else:
                if not item.isfile() or (name == binary and not item.mode & 0o111):
                    raise ValueError("Invalid archive entry or non-executable compiler: " + name)
                with package.extractfile(item) as stream:
                    data = stream.read()
            if name != binary:
                expected = library.pop(name).read_bytes()
                if data.replace(b"\r\n", b"\n") != expected.replace(b"\r\n", b"\n"):
                    raise ValueError("Archived standard library differs from source: " + name)
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(data)
    compiler = root / binary
    if library or not compiler.is_file():
        raise ValueError("Archive is missing the compiler or standard library files")
    if not windows:
        compiler.chmod(0o755)
    return compiler


def run(args, cwd, env):
    print("$", *args)
    result = subprocess.run(args, cwd=cwd, env=env, timeout=180, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(result.stdout, end="")
    result.check_returncode()
    return result.stdout


def validate(archive, source, commit, version, platform):
    if not __debug__ or machine["host_target"]() != TARGETS[platform]:
        raise RuntimeError("Package checks require the native host and Python assertions")
    windows = platform == "windows-x64"
    macos = platform == "macos-arm64"
    with tempfile.TemporaryDirectory(prefix="white package ") as temp:
        work = Path(temp).resolve()
        root = work / "White Language"
        compiler = unpack(archive, root, source, windows)
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE")}
        env.update(WL_PATH=str(root), PATH=str(work / "no-tools"), DEVELOPER_DIR=str(work / "no-xcode"))
        info = run([compiler, "-vV"], work, env).splitlines()
        for expected in ("release: " + version, "commit-hash: " + commit, "host: " + TARGETS[platform],
                         "backend: machine", "linker: white"):
            if expected not in info:
                raise ValueError("Unexpected package identity or defaults, expected " + expected)

        def build(*args):
            trace = run([compiler, *args, "--verbose"], work, env)
            expected = {"backend: machine", "Lowered source through the machine backend"}
            if "-c" not in args:
                expected.add("linker: white")
            if not expected.issubset(trace.splitlines()) or "Program: " in trace or "Using portable LLVM:" in trace:
                raise RuntimeError("Expected machine code and in-process linking")

        (work / "main.wl").write_text(
            'import "sys"\nfunc main() -> Int { if (sys.POINTER_BITS != 64) { return 1; } '
            'print("PASS: default build"); return 0; }\n', encoding="utf-8")
        app = work / ("main.exe" if windows else "main")
        run([compiler, "main.wl"], work, env)
        if "PASS: default build" not in run([app], work, env).splitlines():
            raise RuntimeError("Default executable did not run correctly")
        build("main.wl", "-c")
        machine["check_object"]((work / ("main.obj" if windows else "main.o")).read_bytes())

        for fixture in ("test_lib_export.wl", "test_dll_host.wl"):
            shutil.copyfile(source / "tests/integration/ffi" / fixture, work / fixture)
        build("test_lib_export.wl", "--shared")
        library = "test_lib_export.lib" if windows else "libtest_lib_export" + (".dylib" if macos else ".so")
        build("test_dll_host.wl", library)
        host = work / ("test_dll_host.exe" if windows else "test_dll_host")
        if macos:
            for image in (compiler, app, work / library, host):
                run(["/usr/bin/codesign", "--verify", "--strict", image], work, env)
        # Linux executables do not embed an rpath.
        runtime = dict(env, LD_LIBRARY_PATH=str(work)) if platform.startswith("linux-") else env
        if "PASS: White Language FFI calls" not in run([host], work, runtime).splitlines():
            raise RuntimeError("Default shared library did not work with the White host")
        print("PASS: default compiler and linker without LLVM on", platform)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compile with only the archived wlc and std.")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", choices=TARGETS, required=True)
    args = parser.parse_args()
    validate(args.archive.resolve(), args.source.resolve(), args.commit, args.version, args.platform)
