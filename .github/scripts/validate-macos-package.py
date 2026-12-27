"""Exercise the White Mach-O linker from the final Apple Silicon tarball."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unpack(archive, package, source):
    print("Archive:", archive, sha256(archive))
    with tarfile.open(archive, "r:gz") as bundle:
        bundle.extractall(package, filter="data")
    compiler = package / "bin/wlc"
    if not compiler.is_file() or not os.access(compiler, os.X_OK):
        raise ValueError("Missing or non-executable bin/wlc in the final archive")

    def library(root):
        std = root / "std"
        return {path.relative_to(std): sha256(path) for path in std.rglob("*.wl")}

    files = library(package)
    if not files or files != library(source):
        raise ValueError("Archived standard library differs from the target source")
    print("Compiler:", compiler, sha256(compiler), "standard library files:", len(files))
    return compiler


def run(args, cwd, env, *, error=None, passed=False):
    command = list(map(str, args))
    print("$", *command)
    result = subprocess.run(command, cwd=cwd, env=env, timeout=180, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = result.stdout
    print(output, end="")
    if error:
        if result.returncode != 1 or error not in output:
            raise RuntimeError(f"Expected exit 1 and {error!r}, got {result.returncode}")
    else:
        result.check_returncode()
        if passed and "PASS:" not in output:
            raise RuntimeError("Missing PASS marker from " + command[0])
    return output


def build(compiler, env, level, source, output, *inputs, error=None):
    args = [compiler, source, *inputs, "--backend=machine", "--linker=white",
            "--target=arm64-apple-darwin", level, "--verbose", "-o", output]
    if output.suffix == ".dylib":
        args.append("--shared")
    # WLC can also invoke /usr/bin/xcrun directly. Restrict tool discovery and
    # reject the driver's external command trace even if that command succeeded.
    native = dict(env, PATH="", DEVELOPER_DIR=str(output.parent / "no-xcode"))
    trace = run(args, output.parent, native, error=error)
    if "Lowered source through the machine backend" not in trace or "Program: " in trace:
        raise RuntimeError("Expected machine code generation and in-process White linking")
    if error:
        if output.exists():
            raise RuntimeError("Rejected link left an output image")
    elif not output.is_file():
        raise RuntimeError("Missing linked image: " + str(output))


def check_level(compiler, env, level, ffi, work, inspect):
    bundle = work / level
    bundle.mkdir()
    base = bundle / "libbase.dylib"
    relay = bundle / "libchain.dylib"
    app = bundle / "chain"
    host = bundle / "white-host"
    fixtures = ffi / "fixtures"
    build(compiler, env, level, ffi / "test_lib_export.wl", base)
    build(compiler, env, level, fixtures / "macho_chain_relay.wl", relay, base)
    build(compiler, env, level, fixtures / "macho_chain_host.wl", app, relay)
    build(compiler, env, level, ffi / "test_dll_host.wl", host, base)
    build(compiler, env, level, ffi / "test_dll_host.wl", bundle / "bad", "-lmissing",
          error="LinkError: Could not find Mach-O library 'missing'")

    for image, deps in ((base, []), (relay, [base]), (app, [relay]), (host, [base])):
        inspect(image, ["@rpath/" + dep.name for dep in deps], dylib=image.suffix == ".dylib")
        run(["/usr/bin/codesign", "--verify", "--strict", image], work, env)

    # Clang only builds the independent C consumer. The Python fixture expects
    # the Unix .so spelling next to the script, so alias the same dylib.
    run(["/usr/bin/clang", "-arch", "arm64", ffi / "test_dll_host.c", base,
         "-Wl,-rpath,@loader_path", "-o", bundle / "c-host"], work, env)
    shutil.copyfile(ffi / "test_dll_host.py", bundle / "test_dll_host.py")
    (bundle / "test_lib_export.so").hardlink_to(base)

    def execute(directory):
        for name in (app.name, host.name, "c-host"):
            run([directory / name], work, env, passed=True)
        run([sys.executable, directory / "test_dll_host.py"], work, env, passed=True)

    execute(bundle)
    moved = bundle.rename(work / ("moved " + level))
    execute(moved)
    print("PASS:", level, "White Mach-O linking, signatures and relocated FFI")


def validate(archive, source, commit, version):
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise RuntimeError("Final package validation requires native Apple Silicon")
    if not __debug__:
        raise RuntimeError("Mach-O structure checks require Python assertions")
    # Reuse the layout and signature checks without check(), which would
    # replace WL_PATH with the source checkout.
    inspect = runpy.run_path(str(source / "tests/linker/test_macho_driver.py"))["inspect"]
    with tempfile.TemporaryDirectory(prefix="white-macos-") as temporary:
        work = Path(temporary).resolve()
        package = work / "install"
        compiler = unpack(archive, package, source)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("DYLD_") and k not in ("LD_LIBRARY_PATH", "SDKROOT")}
        env["WL_PATH"] = str(package)
        print("WL_PATH:", package)
        run(["/usr/bin/codesign", "--verify", "--strict", compiler], work, env)
        info = run([compiler, "--version", "--verbose"], work, env)
        for line in ("release: " + version, "commit-hash: " + commit, "host: arm64-apple-darwin"):
            if line not in info.splitlines():
                raise ValueError("Unexpected package identity, expected " + line)
        for level in ("-O0", "-O2", "-Oz"):
            check_level(compiler, env, level, source / "tests/integration/ffi", work, inspect)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    validate(args.archive.resolve(), args.source.resolve(), args.commit, args.version)
