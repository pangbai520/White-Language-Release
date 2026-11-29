"""Save and restore one completed candidate bootstrap generation per platform."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile


SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("bootstrap_resume", SCRIPTS / "bootstrap-resume.py")
resume = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resume)
plan, checkpoint = resume.plan, resume.checkpoint
workspace = resume.load("bootstrap-workspace")
PLATFORMS = ("windows-x64", "linux-x64", "linux-arm64")
FLOW = ".github/workflows/release.yml"
OID = r"[0-9a-f]{40}"
RUN_ID = r"[1-9][0-9]{0,19}"
DIGEST = r"sha256:[0-9a-f]{64}"
ARCHIVE = "snapshot.tar.gz"
MAX_ARCHIVE_SIZE = 256 * 1024 * 1024


def toolchain_id(tools):
    tools = tools.resolve(strict=True)
    details = []
    for path in sorted(tools.rglob("*")):
        name = path.relative_to(tools).as_posix()
        if path.is_symlink():
            if not path.resolve().is_relative_to(tools):
                raise ValueError("Candidate toolchain link points outside the staged tools: " + name)
            details.append((name, "link", os.readlink(path)))
        elif path.is_file():
            details.append((name, stat.S_IMODE(path.stat().st_mode), checkpoint.digest(path)))
    if not details:
        raise ValueError("Candidate bootstrap toolchain is empty")
    return hashlib.sha256(json.dumps(details, separators=(",", ":")).encode("utf-8")).hexdigest()


def read_json(path):
    identity = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(identity, dict):
        raise ValueError("Invalid candidate checkpoint manifest")
    return identity


def write_json(path, contents):
    path.write_text(json.dumps(contents, indent=2) + "\n", encoding="utf-8")


def latest(progress):
    entry = progress / "latest"
    if not entry.exists():
        return None
    name = entry.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"seed-[a-z0-9_]+", name):
        raise ValueError("Invalid candidate checkpoint location")
    slot = progress / name
    if checkpoint.linked(slot) or not slot.is_dir():
        raise ValueError("Invalid candidate checkpoint directory")
    return slot


def copy_parts(source, destination):
    for part in checkpoint.PARTS:
        path = source / part
        out = destination / part
        if checkpoint.linked(path) or checkpoint.linked(out):
            raise ValueError("Candidate checkpoint package contains a linked directory")
        if path.exists():
            shutil.copytree(path, out, dirs_exist_ok=True, symlinks=True)


def remember(progress, package, identity):
    previous = latest(progress)
    slot = Path(tempfile.mkdtemp(prefix="seed-", dir=progress))
    try:
        # The next attempt replaces std and runtime in the live environment.
        # Keep a raw copy here, tar/gzip only the last completed generation.
        copy_parts(package, slot)
        resume.check_binary(slot, identity["platform"])
        if not (slot / "std").is_dir():
            raise ValueError("Candidate checkpoint has no standard library")
        write_json(slot / "build.json", identity)
        marker = progress / "next"
        marker.write_text(slot.name + "\n", encoding="ascii")
        marker.replace(progress / "latest")
    except Exception:
        shutil.rmtree(slot)
        raise
    if previous:
        shutil.rmtree(previous)


def api(repo, suffix):
    output = subprocess.run(["gh", "api", f"repos/{repo}/actions/{suffix}"],
                            check=True, capture_output=True).stdout
    return json.loads(output)


def get_artifact(repo, run_id, platform):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or not re.fullmatch(RUN_ID, run_id):
        raise ValueError("Invalid candidate repository or source_run_id")
    workflow = api(repo, "workflows/release.yml")
    run = api(repo, f"runs/{run_id}")
    if (str(run.get("id")) != run_id or run.get("workflow_id") != workflow.get("id")
            or run.get("path") != FLOW or run.get("event") != "workflow_dispatch"
            or run.get("status") != "completed" or (run.get("head_repository") or {}).get("full_name") != repo):
        raise ValueError("source_run_id is not a completed manual release workflow run in this repository")
    name = f"candidate-bootstrap-{platform}"
    entries = api(repo, f"runs/{run_id}/artifacts?name={name}&per_page=100").get("artifacts", [])
    matches = [entry for entry in entries if entry.get("name") == name and entry.get("expired") is False]
    if len(matches) != 1:
        raise ValueError(f"Run {run_id} has no unique unexpired {name} checkpoint")
    item = matches[0]
    if (str((item.get("workflow_run") or {}).get("id")) != run_id
            or not isinstance(item.get("id"), int) or not re.fullmatch(DIGEST, item.get("digest") or "")
            or not isinstance(item.get("size_in_bytes"), int) or not 0 < item["size_in_bytes"] <= MAX_ARCHIVE_SIZE):
        raise ValueError("Candidate checkpoint artifact has an invalid size, digest or identifier")
    return item


def unpack_artifact(archive, destination, item):
    if archive.stat().st_size > MAX_ARCHIVE_SIZE or "sha256:" + checkpoint.digest(archive) != item["digest"]:
        raise ValueError("Candidate checkpoint does not match the GitHub Actions artifact digest")
    with zipfile.ZipFile(archive) as artifact:
        members = artifact.infolist()
        if len(members) != 1 or members[0].filename != ARCHIVE or members[0].file_size > MAX_ARCHIVE_SIZE:
            raise ValueError("Candidate checkpoint artifact must contain only " + ARCHIVE)
        inner = destination.parent / ARCHIVE
        with artifact.open(members[0]) as reader, inner.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
    resume.extract(inner, destination)


def download_artifact(repo, item, archive):
    with archive.open("wb") as stream:
        subprocess.run(["gh", "api", f"repos/{repo}/actions/artifacts/{item['id']}/zip"],
                       stdout=stream, check=True)


def check_package(package, repo, identity, prior_run):
    metadata = read_json(package / "build.json")
    origin, commit = metadata.get("target", ""), metadata.get("commit", "")
    if not isinstance(origin, str) or not isinstance(commit, str) or not re.fullmatch(OID, origin) or not re.fullmatch(OID, commit):
        raise ValueError("Candidate checkpoint requires full source SHAs")
    version = "0.0.0-candidate." + origin[:12]
    expected = checkpoint.identity(commit, identity["platform"], version)
    expected.update({key: identity[key] for key in ("kind", "seed_tag", "seed_commit", "seed_asset", "toolchain")})
    expected.update(run_id=prior_run, target=origin)
    if any(metadata.get(key) != value for key, value in expected.items()):
        raise ValueError("Candidate checkpoint does not match this platform, seed, toolchain or source run")
    if commit == identity["target"] and origin != commit:
        raise ValueError("Exact-target checkpoint was not stamped for this candidate")
    commits = plan.ordered_commits(repo, identity["seed_commit"], identity["target"])
    if commit not in commits:
        raise ValueError("Candidate checkpoint source is not in the requested bootstrap history")
    if plan.git(repo, "cat-file", "-e", commit + ":.bootstrap-stage1-only", check=False).returncode == 0:
        raise ValueError("A Stage 1 bridge cannot be used as a candidate checkpoint")
    resume.check_snapshot(package, repo, expected)
    resume.check_std_tree(package, repo, commit)
    return expected


def restore(root, progress, identity, prior_run):
    if not identity["seed_asset"]:
        raise ValueError("Candidate resume requires the published seed asset digest")
    repo = os.environ["GITHUB_REPOSITORY"]
    item = get_artifact(repo, prior_run, identity["platform"])
    with tempfile.TemporaryDirectory(prefix=".candidate-restore-", dir=root) as name:
        directory = Path(name)
        archive = directory / "artifact.zip"
        download_artifact(repo, item, archive)
        package = directory / "package"
        package.mkdir()
        unpack_artifact(archive, package, item)
        recorded = check_package(package, root / "source_repo", identity, prior_run)
        commit = recorded["commit"]
        # Reusing a seed does not change the target for which its version was stamped.
        remember(progress, package, dict(recorded, run_id=identity["run_id"]))
        boot = root / "boot_env"
        boot.mkdir()
        copy_parts(package, boot)
        workspace.attach(root, boot)
        if commit == identity["target"]:
            # Fixed-point and package checks still run from this copy.
            copy_parts(package, root / "release_pkg")
            if not (package / "runtime").exists():
                (root / "release_pkg/runtime").rmdir()
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        output.write(f"SOURCE_BASE_COMMIT={commit}\n")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
        output.write(f"- Candidate resume: run `{prior_run}`, `{identity['platform']}`, source `{commit}`\n")
    print(f"Candidate resume: run {prior_run}, source {commit}", flush=True)


def prepare(root, progress, platform, source_run_id):
    target = os.environ["TARGET_COMMIT"]
    seed_commit = os.environ["PUBLISHED_SEED_COMMIT"]
    seed_tag = os.environ["BOOTSTRAP_TAG"]
    seed_asset = json.loads(os.environ["SEED_ASSET_DIGESTS"]).get(platform)
    run_id = os.environ["GITHUB_RUN_ID"]
    if (not re.fullmatch(OID, target) or not re.fullmatch(OID, seed_commit) or not plan.VERSION.fullmatch(seed_tag)
            or "-" in seed_tag.split("+", 1)[0] or not re.fullmatch(RUN_ID, run_id)
            or (seed_asset is not None and not re.fullmatch(DIGEST, seed_asset))):
        raise ValueError("Invalid candidate source or published seed identity")
    progress.mkdir()
    identity = dict(schema=1, kind="candidate-stage2", target=target, platform=platform, seed_commit=seed_commit,
                    seed_tag=seed_tag, seed_asset=seed_asset, run_id=run_id,
                    toolchain=toolchain_id(root / "release_pkg/tools"))
    write_json(progress / "identity.json", identity)
    if source_run_id:
        restore(root, progress, identity, source_run_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("prepare")
    setup.add_argument("--platform", required=True, choices=PLATFORMS)
    setup.add_argument("--source-run-id", default="")
    save = sub.add_parser("record")
    save.add_argument("--package", required=True, type=Path)
    save.add_argument("--commit", required=True)
    sub.add_parser("archive")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    progress = root / ".candidate-bootstrap"
    try:
        if args.command == "prepare":
            prepare(root, progress, args.platform, args.source_run_id)
        elif args.command == "record":
            if not re.fullmatch(OID, args.commit):
                raise ValueError("Invalid candidate bootstrap generation")
            identity = read_json(progress / "identity.json")
            package = workspace.env_path(root, args.package, active=True)
            remember(progress, package, dict(identity, commit=args.commit, version="0.0.0-candidate." + identity["target"][:12]))
        else:
            slot = latest(progress)
            if slot:
                identity = read_json(slot / "build.json")
                resume.snapshot(slot, root / "candidate-checkpoint" / ARCHIVE, identity)
                print("Archived candidate checkpoint at " + identity["commit"], flush=True)
    except (KeyError, TypeError, OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError, zipfile.BadZipFile) as error:
        parser.exit(1, "::error::" + str(error) + "\n")


if __name__ == "__main__":
    main()
