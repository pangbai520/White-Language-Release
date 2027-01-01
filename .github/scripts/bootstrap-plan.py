"""Select a published seed and a checked source bootstrap path."""
import argparse
import fnmatch
import json
from pathlib import Path
import re
import subprocess
import sys

VERSION = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
LAST_LLVM_DEFAULT = "d319a8c9cf2b06de2cdd34de06178eba2059515f"
ASSETS = {
    "windows-x64": "WhiteLanguage-Windows-x64-Portable-*.zip",
    "windows-x32": "WhiteLanguage-Windows-x32-Portable-*.zip",
    **{name: f"whitelang-{name}-*.tar.gz" for name in (
        "linux-x64", "linux-x86", "linux-arm64", "linux-armv7", "macos-x64", "macos-arm64")},
}


def git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          encoding="utf-8", check=check)


def commit(repo, ref):
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").stdout.strip()


def ancestor(repo, older, newer):
    result = git(repo, "merge-base", "--is-ancestor", older, newer, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip())
    return result.returncode == 0


def native_defaults(repo, target):
    return target != LAST_LLVM_DEFAULT and ancestor(repo, LAST_LLVM_DEFAULT, target)


def load_route(repo, target, path):
    if path is None:
        return None
    routes = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(routes, dict):
        raise ValueError("Bootstrap routes must be keyed by final source commit.")
    target = commit(repo, target)
    route = routes.get(target)
    # Untagged alpha4 builds need the same prerelease seed as the last LLVM build.
    if route is None and LAST_LLVM_DEFAULT in routes and native_defaults(repo, target):
        tag = "refs/tags/v0.3.8-alpha4"
        if not git(repo, "tag", "--list", "v0.3.8-alpha4").stdout or ancestor(repo, target, tag):
            route = routes[LAST_LLVM_DEFAULT]
            if route.get("mode") != "linear" or route.get("release") != "v0.3.8-alpha3":
                raise ValueError("Expected the linear bootstrap from v0.3.8-alpha3.")
    if route is None:
        return None
    if not isinstance(route, dict):
        raise ValueError("Invalid bootstrap route.")
    if "extends" in route:
        previous = route["extends"]
        if set(route) != {"extends"} or not isinstance(previous, str) or not re.fullmatch(r"[0-9a-f]{40}", previous):
            raise ValueError("A bootstrap extension requires an exact earlier route target.")
        previous = commit(repo, previous)
        if previous == target or not ancestor(repo, previous, target):
            raise ValueError("A bootstrap extension must move forward from its earlier route target.")
        inherited = load_route(repo, previous, path)
        if inherited is None or "entry" not in inherited:
            raise ValueError("A bootstrap extension requires an existing bridge route.")
        # Reuse the checked fork/merge bridge and check the new suffix as an
        # ordinary forward build. The old merge is also a usable repair seed.
        suffix = ordered_commits(repo, previous, target)
        return dict(inherited, target=target, commits=inherited["commits"] + suffix)
    seed = route.get("seed", "")
    steps = route.get("steps", [])
    mode = route.get("mode")
    if mode not in (None, "direct", "bridge", "linear"):
        raise ValueError("Unknown bootstrap route mode.")
    if mode in ("direct", "linear"):
        release = route.get("release", "")
        if (not isinstance(seed, str) or not re.fullmatch(r"[0-9a-f]{40}", seed)
                or steps or not isinstance(release, str) or not VERSION.fullmatch(release)):
            raise ValueError(f"A {mode} bootstrap requires an exact release and full seed commit, without explicit steps.")
        seed = commit(repo, seed)
        if seed == target or commit(repo, "refs/tags/" + release) != seed:
            raise ValueError("The pinned bootstrap release does not match the seed source.")
        if mode == "linear":
            # Pin a prerelease without bypassing any compiler generation.
            return dict(seed=seed, release=release, target=target, commits=ordered_commits(repo, seed, target))
        return dict(seed=seed, release=release, target=target, commits=[target])
    if not isinstance(seed, str) or not re.fullmatch(r"[0-9a-f]{40}", seed) or not isinstance(steps, list) or not steps or not all(
            isinstance(step, str) and re.fullmatch(r"[0-9a-f]{40}", step) for step in steps):
        raise ValueError("A bootstrap route requires full seed and step commits.")
    seed = commit(repo, seed)
    previous = seed
    path_commits = []
    if mode == "bridge":
        release = route.get("release", "")
        entry = route.get("entry", "")
        if not isinstance(release, str) or not VERSION.fullmatch(release) or commit(repo, release) != seed:
            raise ValueError("The pinned bridge release does not match the seed source.")
        if not isinstance(entry, str) or not re.fullmatch(r"[0-9a-f]{40}", entry):
            raise ValueError("A bootstrap bridge requires a full entry commit.")
        entry = commit(repo, entry)
        parents = git(repo, "show", "-s", "--format=%P", target).stdout.split()
        entry_parents = git(repo, "show", "-s", "--format=%P", entry).stdout.split()
        endpoint = commit(repo, steps[-1])
        fork = git(repo, "merge-base", seed, endpoint).stdout.strip()
        # The published compiler crosses only the declared fork edge. All later
        # generations use the normal forward-only checks, including on repair.
        if seed not in parents or len(entry_parents) != 1 or entry_parents[0] != fork or ancestor(repo, entry, seed):
            raise ValueError("Bridge entry must be the first commit after the seed branch's fork, with the seed a final merge parent.")
        if not ancestor(repo, entry, endpoint):
            raise ValueError("Bridge entry must lead forward to the route endpoint.")
        path_commits.append(entry)
        previous = entry
    for step in steps:
        step = commit(repo, step)
        if step == previous or not ancestor(repo, previous, step):
            raise ValueError("Bootstrap route steps must move forward from the selected seed.")
        # Each leg must satisfy the same source-history checks as a linear build.
        path_commits.extend(ordered_commits(repo, previous, step))
        previous = step
    parents = git(repo, "show", "-s", "--format=%P", target).stdout.split()
    if len(parents) < 2 or previous not in parents:
        raise ValueError("Bootstrap route must end at a direct parent of the final merge.")
    if git(repo, "rev-parse", previous + "^{tree}").stdout != git(repo, "rev-parse", target + "^{tree}").stdout:
        raise ValueError("Bootstrap route parent and final merge must have identical trees.")
    result = dict(seed=seed, steps=steps, target=target, commits=path_commits + [target])
    if mode == "bridge":
        result.update(release=release, entry=entry)
    return result


def ordered_commits(repo, base, target, route=None):
    base, target = commit(repo, base), commit(repo, target)
    if route is not None:
        if target != route["target"]:
            raise ValueError("Bootstrap route belongs to another target.")
        path = route["commits"]
        # Even an identical tree is rebuilt under the release merge's own SHA.
        if base == route["seed"]:
            return path
        if base not in path[:-1]:
            raise ValueError("Bootstrap seed or snapshot is outside the explicit route.")
        return path[path.index(base) + 1:]
    if not ancestor(repo, base, target):
        raise ValueError("The bootstrap seed is not an ancestor of the requested source.")
    result = []
    previous = base
    for oid in git(repo, "rev-list", "--topo-order", "--reverse", f"{base}..{target}").stdout.split():
        parents = git(repo, "show", "-s", "--format=%P", oid).stdout.split()
        changed = git(repo, "diff", "--name-only", parents[0], oid, "--",
                      "src", "std", "runtime", ".bootstrap-stage1-only").stdout.strip()
        # A README-only side branch is not a compiler generation. The final
        # commit is still built so version stamping binds to the release SHA.
        if not changed and oid != target:
            continue
        if not ancestor(repo, previous, oid):
            raise ValueError(f"Source-changing branches diverge at {oid[:12]}. "
                             "Provide a linear bootstrap bridge instead of checking out older source mid-build.")
        result.append(oid)
        previous = oid
    return result


def json_stream(text):
    decoder = json.JSONDecoder()
    while text.strip():
        value, offset = decoder.raw_decode(text.lstrip())
        text = text.lstrip()[offset:]
        yield from value if isinstance(value, list) else [value]


def choose_seed(repo, target, releases, platforms, route=None):
    target = commit(repo, target)
    candidates = []
    for release in releases:
        tag = release.get("tag_name", "")
        pinned = route is not None and route.get("release") == tag
        if route is not None and route.get("release") and not pinned:
            continue
        if not VERSION.fullmatch(tag) or release.get("draft") or (release.get("prerelease") and not pinned):
            continue
        # Do not trust the prerelease bit alone, old releases may have been
        # published with the wrong flag by an earlier workflow.
        if "-" in tag.split("+", 1)[0] and not pinned:
            continue
        names = [asset["name"] if isinstance(asset, dict) else asset for asset in release.get("assets", [])]
        if not all(any(fnmatch.fnmatchcase(name, ASSETS[platform].replace("*", tag[1:])) for name in names)
                   for platform in platforms):
            continue
        try:
            source = commit(repo, tag)
        except subprocess.CalledProcessError:
            continue
        if source == target or (not pinned and not ancestor(repo, source, target)):
            continue
        if route is not None and source != route["seed"]:
            continue
        distance = int(git(repo, "rev-list", "--count", f"{source}..{target}").stdout)
        candidates.append((distance, tag, source))
    if not candidates:
        if route is not None and route.get("release"):
            raise ValueError("Pinned bootstrap release " + route["release"] + " is unavailable or lacks the requested platform assets. No fallback seed will be used.")
        raise ValueError("No published stable ancestor has all requested platform assets. "
                         "Check the source tags and release assets, no unrelated seed will be used.")
    _, tag, source = min(candidates)
    return tag, source, target


def native_platforms(repo, target, operation):
    # alpha3 was the first published seed with White linking on all four hosts.
    # Rebuilding it (or an older release) still needs its original toolchain.
    if operation == "repair" and ancestor(repo, target, "refs/tags/v0.3.8-alpha3"):
        return []
    return ["windows-x64", "linux-x64", "linux-arm64", "macos-arm64"]


def native_matrix(tag, builds, platforms):
    return [dict(os_name=row["os_name"], runner=row["runner"],
                 seed_asset=ASSETS[row["os_name"]].replace("*", tag[1:]))
            for row in builds if row["os_name"] in platforms]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    select = sub.add_parser("select")
    select.add_argument("--source", type=Path, required=True)
    select.add_argument("--target", required=True)
    select.add_argument("--releases", type=Path, required=True)
    select.add_argument("--platforms", required=True)
    select.add_argument("--build-matrix", type=json.loads, default=[])
    select.add_argument("--operation", dest="build_operation", choices=("", "validate", "repair"), default="")
    select.add_argument("--github-output", type=Path, required=True)
    select.add_argument("--summary", type=Path)
    order = sub.add_parser("order")
    order.add_argument("--source", type=Path, required=True)
    order.add_argument("--base", required=True)
    order.add_argument("--target", required=True)
    order.add_argument("--route-file", type=Path)
    select.add_argument("--route-file", type=Path)
    args = parser.parse_args()
    route = load_route(args.source, args.target, args.route_file)
    if args.operation == "order":
        # Git Bash retains CR in word splitting, emit the revision protocol as
        # bytes so Windows text-mode stdout cannot turn LF into CRLF.
        commits = ordered_commits(args.source, args.base, args.target, route)
        sys.stdout.buffer.write("".join(oid + "\n" for oid in commits).encode("ascii"))
        return
    platforms = args.platforms.split(",")
    if not platforms or any(platform not in ASSETS for platform in platforms):
        raise ValueError("Unknown bootstrap platform list.")
    tag, source, target = choose_seed(args.source, args.target,
                                      json_stream(args.releases.read_text(encoding="utf-8")), platforms, route)
    commits = ordered_commits(args.source, source, target, route)
    hosts = native_platforms(args.source, target, args.build_operation)
    native = native_matrix(tag, args.build_matrix, hosts)
    defaults = bool(native) and native_defaults(args.source, target)
    with args.github_output.open("a", encoding="utf-8") as stream:
        stream.write(f"bootstrap_tag={tag}\nsource_base_commit={source}\ntarget_commit={target}\n")
        stream.write(f"native_matrix={json.dumps(native)}\n")
        stream.write(f"native_platforms={json.dumps(hosts)}\n")
        stream.write(f"native_defaults={json.dumps(defaults)}\n")
    summary = ["### Bootstrap plan", "", f"- Seed release: `{tag}`", f"- Seed source: `{source}`",
               f"- Target source: `{target}`", f"- Compiler generations to visit: {len(commits)}", "",
               "```text", *commits, "```", ""]
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as stream:
            stream.write("\n".join(summary))
    print(f"Selected {tag}, {len(commits)} forward source steps.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"::error::{error}", file=sys.stderr)
        sys.exit(1)
