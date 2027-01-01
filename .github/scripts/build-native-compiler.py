import argparse
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


spec = importlib.util.spec_from_file_location("machine", Path(__file__).with_name("validate-machine.py"))
machine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(machine)

TARGETS = machine.TARGETS


def stamp(path, version, commit, date):
    # The checkout is unstamped when the LLVM bootstrap came from the cache.
    text = path.read_text(encoding="utf-8")
    for key, value in (("VERSION", version), ("REVISION", commit), ("COMMIT_DATE", date)):
        pattern = rf"^(\s*const\s+{key}\s*(?:->|:)\s*String\s*=).*"
        text, count = re.subn(pattern, rf'\1 "{value}";', text, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"Expected one {key} declaration in {path}")
    path.write_text(text, encoding="utf-8", newline="\n")


def build(source, package, platform, version, commit):
    if not __debug__:
        raise RuntimeError("Compiler fixed-point checks require Python assertions")
    target = TARGETS[platform]
    if machine.host_target() != target:
        raise ValueError(f"Expected a native {target} runner")
    revision, date = subprocess.check_output(
        ["git", "show", "-s", "--format=%H%n%cs", "HEAD"], cwd=source, text=True).splitlines()
    if revision != commit or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version):
        raise ValueError("Unexpected White source commit or release version")

    windows = platform == "windows-x64"
    compiler = package / "bin" / ("wlc.exe" if windows else "wlc")
    resources = [Path("wlc.rc").resolve()] if windows else []
    with tempfile.TemporaryDirectory(dir=package.parent, prefix="white-release-") as directory:
        work = Path(directory)
        shutil.copytree(source / "src", work / "src")
        shutil.copytree(package / "std", work / "std")
        stamp(work / "src/wlc.wl", version, commit, date)
        validation = machine.Validation(argparse.Namespace(
            source=work, wlc=compiler, artifacts=work / "bootstrap", std_root=None,
            clang=None, levels=["-O2"], linker="white", native_only=True))
        validation.self_build(resources)
        info = validation.required([validation.compiler, "-vV"], 30).splitlines()
        for line in (f"release: {version}", f"commit-hash: {commit}", f"commit-date: {date}", f"host: {target}"):
            if line not in info:
                raise ValueError(f"Unexpected native compiler identity, expected {line}")
        validation.compiler.replace(compiler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build the release compiler with White.")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--platform", choices=TARGETS, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    build(args.source.resolve(), args.package.resolve(), args.platform, args.version, args.commit)
