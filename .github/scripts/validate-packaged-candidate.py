"""Check the finished release packages on a fresh native runner."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


TARGETS = {
    "windows-x64": ("win32", {"amd64", "x86_64"}, "x86_64-pc-windows-msvc"),
    "linux-x64": ("linux", {"amd64", "x86_64"}, "x86_64-unknown-linux-gnu"),
    "linux-arm64": ("linux", {"arm64", "aarch64"}, "aarch64-unknown-linux-gnu"),
}


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(args, log, cwd, env=None, timeout=90):
    command = [str(arg) for arg in args]
    with log.open("a", encoding="utf-8") as stream:
        stream.write("\nCOMMAND " + repr(command) + "\n")
        stream.flush()
        child = subprocess.run(command, cwd=cwd, env=env, stdout=stream,
                               stderr=subprocess.STDOUT, timeout=timeout)
    if child.returncode:
        raise RuntimeError(f"Exit {child.returncode}: {command}, see {log.name}")


def install(package, dest, log):
    dest.mkdir()
    if package.suffix == ".exe":
        run([package, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-",
             "/DIR=" + str(dest), "/LOG=" + str(log.with_suffix(".setup.log"))],
            log, dest.parent, timeout=300)
    elif package.suffix == ".zip":
        with zipfile.ZipFile(package) as archive:
            archive.extractall(dest)
    else:
        with tarfile.open(package, "r:gz") as archive:
            archive.extractall(dest, filter="data")


def check_package(args, package, expected, target, result):
    log = args.artifacts / (package.name + ".log")
    with tempfile.TemporaryDirectory(prefix="white-candidate-") as temporary:
        root = Path(temporary)
        installed = root / "White Language"
        install(package, installed, log)

        windows = sys.platform == "win32"
        suffix = ".exe" if windows else ""
        compiler = installed / "bin" / ("wlc" + suffix)
        result["compiler_sha256"] = sha256(compiler)
        if result["compiler_sha256"] != expected:
            raise RuntimeError("Installed WLC differs from the compiler that was packaged")
        if not (installed / "std").is_dir():
            raise RuntimeError("Package is missing std")

        empty_path = root / "empty-path"
        empty_path.mkdir()
        clean = os.environ.copy()
        for key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "LIBRARY_PATH", "LIB", "LIBPATH",
                    "CPATH", "INCLUDE", "CC", "CXX", "WL_SYSROOT"):
            clean.pop(key, None)
        clean.update(PATH=str(empty_path), WL_PATH=str(installed),
                     TEMP=str(root), TMP=str(root), TMPDIR=str(root))
        version_log = log.with_suffix(".version.txt")
        run([compiler, "--version", "--verbose"], version_log, root, clean, timeout=30)
        version = version_log.read_text(encoding="utf-8", errors="replace")
        for line in (f"release: {args.version}", f"commit-hash: {args.commit}", f"host: {target}"):
            if line not in version.splitlines():
                raise RuntimeError(f"Packaged WLC version output is missing {line!r}")

        # The artifact stays intact, only this temporary installation loses its tools.
        tools = installed / "tools"
        if tools.exists():
            tools.rename(root / "parked-tools")
        flags = ["--backend=machine", "--linker=white", "--verbose"]
        run([compiler, "--version"], log, root, clean, timeout=30)

        for level in ("O0", "O2", "Oz"):
            work = root / level
            work.mkdir()
            entry = work / "probe.wl"
            entry.write_text('func main() -> Int { print("PASS: packaged machine executable"); return 0; }\n',
                             encoding="utf-8")
            executable = work / ("probe" + suffix)
            evidence = log.with_suffix(f".{level}.log")
            run([compiler, entry, *flags, "-" + level, "-o", executable], evidence, work, clean)
            run([executable], evidence, work, clean, timeout=30)

            fixtures = args.source / "tests/integration/ffi"
            for name in ("test_lib_export.wl", "test_dll_host.wl", "test_dll_host.py"):
                shutil.copyfile(fixtures / name, work / name)
            run([compiler, "test_lib_export.wl", *flags, "-" + level, "--shared"], evidence, work, clean)
            ffi_env = clean.copy()
            if windows:
                library = work / "test_lib_export.lib"
                dll = work / "test_lib_export.dll"
                if not dll.is_file() or not library.is_file():
                    raise RuntimeError("Shared output is missing its DLL or import library")
            else:
                library = work / "libtest_lib_export.so"
                shutil.copyfile(library, work / "test_lib_export.so")
                ffi_env["LD_LIBRARY_PATH"] = str(work)
            host = work / ("ffi-host" + suffix)
            run([compiler, "test_dll_host.wl", library, *flags, "-" + level, "-o", host],
                evidence, work, clean)
            run([host], evidence, work, ffi_env, timeout=30)
            run([sys.executable, "-B", "-I", "test_dll_host.py"], evidence, work, ffi_env, timeout=30)

            checks = evidence.read_text(encoding="utf-8", errors="replace")
            for marker in ("Lowered source through the machine backend", "image with White",
                           "PASS: packaged machine executable", "PASS: White Language FFI calls",
                           "PASS: Python FFI"):
                if marker not in checks:
                    raise RuntimeError(f"{package.name} {level}: no evidence of {marker!r}")
            result["levels"].append(level)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--platform", choices=TARGETS, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    for key in ("packages", "source", "artifacts"):
        setattr(args, key, getattr(args, key).resolve())
    args.artifacts.mkdir(parents=True, exist_ok=True)

    host, arches, target = TARGETS[args.platform]
    machine = platform.machine().lower()
    report = dict(commit=args.commit, version=args.version, target=target, platform=platform.platform(),
                  machine=machine, runner_image=os.getenv("ImageOS"), runner_version=os.getenv("ImageVersion"),
                  glibc=os.confstr("CS_GNU_LIBC_VERSION") if sys.platform == "linux" else None, packages={})
    try:
        if sys.platform != host or machine not in arches:
            raise RuntimeError(f"Expected native {args.platform}, got {sys.platform}/{machine}")
        expected = (args.packages / "compiler.sha256").read_text(encoding="ascii").split()[0]
        if host == "win32":
            names = [f"WhiteLanguage-Windows-x64-Setup-{args.version}.exe",
                     f"WhiteLanguage-Windows-x64-Portable-{args.version}.zip"]
        else:
            names = [f"whitelang-{args.platform}-{args.version}.tar.gz"]
        for name in names:
            package = args.packages / name
            result = dict(sha256=sha256(package), levels=[])
            report["packages"][name] = result
            check_package(args, package, expected, target, result)
            print(f"PASS: {name} on {machine}, O0/O2/Oz", flush=True)
    except (OSError, RuntimeError, subprocess.TimeoutExpired, tarfile.TarError, zipfile.BadZipFile) as error:
        report["error"] = str(error)
        print(f"::error::{error}", file=sys.stderr)
        return 1
    finally:
        (args.artifacts / "package-results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
